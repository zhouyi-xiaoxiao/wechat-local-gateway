"""Unit tests for agentx_contacts (GW7 people paging, GW8 export, GW14 changes, GW18 origin).

Pure SQLite fixtures; nothing touches Weixin or the live state directory.
Run from the app directory:  python -m unittest tests.test_agentx_contacts
"""

import base64
import calendar
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
import agentx_contacts as AC  # noqa: E402
import agentx_reads as AR  # noqa: E402


def _varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def pb_int(field, value):
    return _varint(field << 3) + _varint(value)


def pb_len(field, data):
    data = data.encode("utf-8") if isinstance(data, str) else data
    return _varint((field << 3) | 2) + _varint(len(data)) + data


def phones_field(*numbers):
    body = pb_int(1, len(numbers)) + b"".join(pb_len(2, pb_len(1, n)) for n in numbers)
    return pb_len(14, body)


def utc(*parts):
    return calendar.timegm(parts + (0,) * (6 - len(parts)))


NOW = utc(2026, 10, 27, 12, 0, 0)       # GMT (BST ended 2026-10-25 01:00 UTC)
ADD_A = utc(2026, 10, 17, 10, 0, 0)
ADD_B = utc(2026, 9, 1, 8, 0, 0)
ADD_C = utc(2020, 1, 1)
CONTACT_COLUMNS = (
    "id INTEGER PRIMARY KEY, username TEXT, local_type INTEGER, alias TEXT, flag INTEGER, "
    "delete_flag INTEGER, verify_flag INTEGER, remark TEXT, remark_quan_pin TEXT, "
    "remark_pin_yin_initial TEXT, nick_name TEXT, pin_yin_initial TEXT, quan_pin TEXT, "
    "chat_room_notify INTEGER, description TEXT, extra_buffer BLOB"
)
MSG_COLUMNS = ("local_id INTEGER, server_id INTEGER, local_type INTEGER, sort_seq INTEGER, "
               "real_sender_id INTEGER, create_time INTEGER, source TEXT, message_content TEXT")


def _text_factory(data):
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data


class Fixture:
    def __init__(self, directory):
        self.base = pathlib.Path(directory)
        self.contact = self.base / "contact.db"
        self.session = self.base / "session.db"
        self.shards = [self.base / "message_0.db", self.base / "message_1.db"]
        self.build()

    # -- contact.db ------------------------------------------------------
    def build(self):
        conn = sqlite3.connect(self.contact)
        conn.execute(f"CREATE TABLE contact ({CONTACT_COLUMNS})")
        extra_a = (pb_int(2, 1) + pb_len(5, "GB") + pb_int(8, 14) + phones_field("13800138000")
                   + pb_len(30, "1,2") + pb_int(41, ADD_A))
        extra_b = pb_int(8, 30) + pb_int(41, ADD_B) + pb_len(30, "")
        extra_c = pb_int(8, 81) + pb_int(41, ADD_C)
        rows = [
            (1, "wxid_self", 1, "me", 3, 0, 0, "", "", "", "示例用户", "SLYH", "example_user", 0, "", None),
            (2, "wxid_a", 1, "aa", 0x803, 0, 0, "王🙂Ａ，读书会", "", "", "小A", "XA", "xiaoa", 0,
             "电话：13800138000\n第二行", extra_a),
            (3, "wxid_b", 1, "", 0x203, 0, 0, "B line", "", "", "Bee", "B", "bee", 1, "", extra_b),
            (4, "wxid_c", 1, "", 3, 0, 0, "Cee", "", "", "cee", "C", "cee", 0, "", extra_c),
            (5, "gh_news", 1, "", 3, 0, 8, "", "", "", "News", "N", "news", 0, "", None),
            (6, "room1@chatroom", 2, "", 0x802, 0, 0, "", "", "", "读书会", "DSH", "dushuhui", 0, "", pb_int(8, 5)),
            (7, "wxid_s", 3, "", 0, 0, 0, "", "", "", "Stranger", "S", "stranger", 0, "", None),
            (8, "wxid_d", 1, "", 3, 0, 0, None, "", "", "Dee", "D", "dee", 0, "", b"\xff\xff"),
            (9, "room2@chatroom", 2, "", 2, 0, 0, "", "", "", "读书会", "", "", 1, "", None),
        ]
        conn.executemany("INSERT INTO contact VALUES(" + ",".join("?" * 16) + ")", rows)
        # invalid UTF-8 stored as TEXT (exact bytes must survive export)
        conn.execute("UPDATE contact SET remark = CAST(X'44E4B8' AS TEXT) WHERE username='wxid_d'")
        conn.execute("CREATE TABLE contact_label (label_id_ INTEGER, label_name_ TEXT, sort_order_ INTEGER)")
        conn.executemany("INSERT INTO contact_label VALUES(?,?,?)", [(1, "家人", 0), (2, "好友们", 1)])
        conn.execute("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, owner TEXT, ext_buffer BLOB)")
        conn.executemany("INSERT INTO chat_room VALUES(?,?,?,?)",
                         [(6, "room1@chatroom", "wxid_a", None), (9, "room2@chatroom", "wxid_c", None)])
        conn.execute("CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER)")
        conn.executemany("INSERT INTO chatroom_member VALUES(?,?)",
                         [(6, 1), (6, 2), (6, 3), (9, 1), (9, 2), (9, 4)])
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.session)
        conn.execute("CREATE TABLE SessionTable (username TEXT, unread_count INTEGER, is_hidden INTEGER, "
                     "last_timestamp INTEGER, sort_timestamp INTEGER)")
        conn.executemany("INSERT INTO SessionTable VALUES(?,?,?,?,?)", [
            ("wxid_a", 0, 0, NOW - 3600, NOW - 3600),
            ("room1@chatroom", 2, 0, NOW - 7200, NOW - 7200),
            ("room2@chatroom", 0, 0, NOW - 86400, NOW - 86400),
        ])
        conn.commit()
        conn.close()
        # message_0 = newer shard, message_1 = older shard (different Name2Id rowids)
        self._shard(self.shards[0], [(5, "wxid_self"), (7, "wxid_a"), (8, "wxid_b"), (9, "wxid_c")], {
            "wxid_a": [
                (1, 7, utc(2026, 10, 20, 22, 30), 1, "outside window (Oct 20 23:30 BST)"),
                (2, 7, utc(2026, 10, 21, 22, 59), 1, "Oct 21 23:59 BST"),
                (3, 5, utc(2026, 10, 21, 23, 30), 1, "Oct 22 00:30 BST (mine)"),
                (4, 7, utc(2026, 10, 24, 23, 30), 1, "Oct 25 00:30 BST"),
                (5, 5, utc(2026, 10, 24, 23, 40), 1, "Oct 25 mine"),
                (6, 7, NOW - 600, 1, "today"),
                (7, 0, NOW - 500, 10000, "\"小A\" 撤回了一条消息"),
            ],
            "wxid_b": [(1, 8, NOW - 86400 * 3, 1, "hi")],
            "wxid_c": [
                (1, 0, ADD_C, 10000, "Greetings shown above"),
                (2, 9, ADD_C + 1, 1, "I've accepted your friend request. Now let's chat!"),
                (3, 9, ADD_C + 30, 1, "hello"),
            ],
        })
        self._shard(self.shards[1], [(2, "wxid_self"), (3, "wxid_a"), (4, "wxid_b")], {
            "wxid_a": [
                (1, 3, ADD_A - 120, 1, "我是群聊“读书会”的小A"),
                (2, 3, ADD_A - 60, 1, "你好"),
                (3, 0, ADD_A - 1, 10000, "小A刚刚把你添加到通讯录，现在可以开始聊天了。"),
                (4, 0, ADD_A, 10000, "你已添加了小A，以上是打招呼的消息。"),
            ],
            "wxid_b": [
                (1, 2, ADD_B - 30, 1, "I'm 示例用户"),
                (2, 0, ADD_B, 10000, "Bee通过了你的朋友验证请求，以上是打招呼的消息。"),
            ],
        })

    def _shard(self, path, name2id, tables):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE Name2Id (user_name TEXT, is_session INTEGER)")
        conn.executemany("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?,?,0)", name2id)
        for user, rows in tables.items():
            table = AR.table_name(user)
            conn.execute(f'CREATE TABLE "{table}" ({MSG_COLUMNS})')
            conn.executemany(
                f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,?)',
                [(i, i, t, ct * 1000 + i, s, ct, None, c) for i, s, ct, t, c in rows])
        conn.commit()
        conn.close()

    def db(self):
        files = {"contact\\contact.db": self.contact, "session\\session.db": self.session,
                 "message\\message_0.db": self.shards[0], "message\\message_1.db": self.shards[1]}

        class FakeDB:
            wxid = "wxid_self"
            unkeyed = []
            _db_files = [(rel, str(path), 0) for rel, path in files.items()]

            def _message_dbs(self):
                return ["message\\message_0.db", "message\\message_1.db"]

            def _open(self, rel):
                conn = sqlite3.connect(files[rel])
                conn.row_factory = sqlite3.Row
                conn.text_factory = _text_factory
                return conn

        return FakeDB()

    def execute(self, sql, args=()):
        conn = sqlite3.connect(self.contact)
        conn.execute(sql, args)
        conn.commit()
        conn.close()


class AgentxContactsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.fx = Fixture(self._tmp.name)
        self.db = self.fx.db()
        self._env = mock.patch.dict(os.environ, {
            "AGENTX_CONTACTS_STATE_DIR": str(pathlib.Path(self._tmp.name) / "state")})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    # -- time zone helpers ------------------------------------------------
    def test_europe_london_offsets_and_midnights(self):
        _, fn = AC.tz_offset_function("Europe/London")
        self.assertEqual(fn(utc(2026, 10, 25, 0, 59)), 3600)
        self.assertEqual(fn(utc(2026, 10, 25, 1, 0)), 0)
        self.assertEqual(fn(utc(2026, 3, 29, 0, 59)), 0)
        self.assertEqual(fn(utc(2026, 3, 29, 1, 0)), 3600)
        start, dates = AC.day_window(NOW, fn)
        self.assertEqual(start, utc(2026, 10, 20, 23, 0))  # Oct 21 00:00 BST
        self.assertEqual(len(dates), 7)
        with self.assertRaises(ValueError):
            AC.tz_offset_function("Mars/Base")
        name, fixed = AC.tz_offset_function(None, "480")
        self.assertEqual(fixed(0), 8 * 3600)

    # -- GW7 -------------------------------------------------------------
    def test_people_paging_walks_every_friend_once(self):
        seen = []
        cursor = None
        pages = 0
        while True:
            payload = {"friendsOnly": "1", "limit": "2", "all": "1", "now": NOW}
            if cursor:
                payload["cursor"] = cursor
            page = AC.people(self.db, payload)
            pages += 1
            seen.extend(item["username"] for item in page["data"])
            self.assertEqual(page["total"], 5)
            cursor = page["nextCursor"]
            if not cursor:
                self.assertFalse(page["hasMore"])
                break
        self.assertEqual(seen, ["wxid_a", "wxid_b", "wxid_c", "wxid_d", "wxid_self"])
        self.assertEqual(pages, 3)
        by_offset = AC.people(self.db, {"friendsOnly": 1, "offset": 3, "limit": 10, "now": NOW})
        self.assertEqual([i["username"] for i in by_offset["data"]], ["wxid_d", "wxid_self"])
        self.assertIsNone(by_offset["nextOffset"])
        with self.assertRaises(ValueError):
            AC.people(self.db, {"cursor": "c1.!!!"})
        with self.assertRaises(ValueError):
            AC.people(self.db, {"cursor": AC._encode_cursor("wxid_a"), "order": "relevance"})

    def test_people_stats_days7_and_common_groups(self):
        page = AC.people(self.db, {"username": "wxid_a", "now": NOW})
        item = page["data"][0]
        stats = item["stats"]
        # 8 conversational messages over both shards (system notices excluded)
        self.assertEqual(stats["n"], 8)
        self.assertEqual(stats["nSelf"], 2)
        # local days: Oct 21, Oct 22 (mine), Oct 25 (both), Oct 27; Oct 20 is outside the window
        self.assertEqual(stats["days7"], 4)
        self.assertEqual(stats["days7Self"], 2)
        self.assertEqual(stats["days7In"], 3)
        self.assertEqual(stats["days7Both"], 1)
        self.assertEqual(page["days7Window"]["tz"], "Europe/London")
        utc_days = AC.people(self.db, {"username": "wxid_a", "now": NOW, "tz": "UTC"})["data"][0]["stats"]
        self.assertEqual(utc_days["days7"], 3)  # UTC dates: Oct 21, Oct 24, Oct 27
        self.assertEqual(item["commonGroupCount"], 2)
        self.assertEqual([g["chatId"] for g in item["commonGroups"]], ["room1@chatroom", "room2@chatroom"])
        self.assertEqual(item["labels"], ["家人", "好友们"])
        self.assertTrue(item["pinned"])
        self.assertEqual(item["addedAt"], ADD_A)
        self.assertEqual(item["addScene"], {"code": 14, "label": "群聊"})
        # compatible with agentx_reads.collect_stats for the shared fields
        legacy = AR.collect_stats(self.db, ["wxid_a"], now=NOW)["wxid_a"]
        for key in AR.STATS_FIELDS + ("first", "last", "lastIn", "lastOut", "lastFromSelf"):
            self.assertEqual(stats[key], legacy[key], key)

    def test_people_relevance_search_is_compatible(self):
        result = AC.people(self.db, {"q": "bee", "now": NOW})
        self.assertEqual([i["username"] for i in result["data"]], ["wxid_b"])
        self.assertEqual(result["order"], "relevance")
        self.assertTrue(result["data"][0]["muted"])

    # -- GW8 -------------------------------------------------------------
    def test_export_is_byte_exact_and_hashed(self):
        result = AC.export(self.db, {"verify": "1", "save": "1"})
        rows = {row["username"]: row for row in result["data"]}
        self.assertNotIn("wxid_s", rows)          # stranger without remark/pin is not "saved"
        self.assertIn("room1@chatroom", rows)
        self.assertEqual(rows["wxid_a"]["remark"], "王🙂Ａ，读书会")
        self.assertEqual(rows["wxid_a"]["phones"], ["13800138000"])
        self.assertEqual(rows["wxid_a"]["labelIds"], [1, 2])
        self.assertTrue(rows["room1@chatroom"]["pinned"])
        self.assertTrue(rows["room1@chatroom"]["muted"])
        self.assertIsNone(rows["room1@chatroom"]["addScene"])  # group buffers are not read as people
        # U+2028 cannot travel in a bridge result line -> exact bytes in b64
        self.assertEqual(base64.b64decode(rows["wxid_b"]["b64"]["remark"]).decode("utf-8"), "B line")
        self.assertNotIn(" ", rows["wxid_b"]["remark"])
        self.assertEqual(base64.b64decode(rows["wxid_d"]["b64"]["remark"]), b"D\xe4\xb8")
        verification = result["verification"]
        self.assertEqual(verification["byteMismatches"], 0)
        self.assertEqual(verification["rowHashErrors"], 0)
        self.assertEqual(verification["snapshotHashRecomputed"], result["snapshotHash"])
        self.assertEqual(result["snapshotHash"], AC.snapshot_hash(result["data"]))
        # the bridge line protocol: no row JSON may contain a splitlines() breaker
        line = json.dumps(result["data"], ensure_ascii=False)
        self.assertEqual(len(line.splitlines()), 1)
        self.assertTrue((pathlib.Path(os.environ["AGENTX_CONTACTS_STATE_DIR"]) / "exports"
                         / f"{result['snapshotId']}.json").exists())
        again = AC.export(self.db, {})
        self.assertEqual(again["snapshotHash"], result["snapshotHash"])
        no_phones = AC.export(self.db, {"includePhones": "0"})
        self.assertNotIn("phones", no_phones["data"][0])

    def test_diff_against_saved_export_checks_target_set(self):
        saved = AC.export(self.db, {"save": 1})
        self.fx.execute("UPDATE contact SET remark='Cee 2' WHERE username='wxid_c'")
        result = AC.diff(self.db, {"snapshotId": saved["snapshotId"], "usernames": "wxid_c"})
        self.assertEqual(result["changedUsers"], ["wxid_c"])
        self.assertTrue(result["target"]["equal"])
        wrong = AC.diff(self.db, {"snapshotId": saved["snapshotId"], "usernames": ["wxid_a"]})
        self.assertFalse(wrong["target"]["equal"])
        self.assertEqual(wrong["target"]["unexpected"], ["wxid_c"])
        with self.assertRaises(LookupError):
            AC.diff(self.db, {"snapshotId": "contacts-20260101T000000Z-000000000000"})
        with self.assertRaises(ValueError):
            AC.diff(self.db, {"snapshotId": "../x"})

    # -- GW14 ------------------------------------------------------------
    def test_snapshot_changes_feed(self):
        first = AC.snapshot(self.db, {})
        self.assertTrue(first["baseline"])
        self.assertEqual(first["changes"], 0)
        quiet = AC.snapshot(self.db, {"trigger": "watcher"})
        self.assertFalse(quiet["baseline"])
        self.assertEqual(quiet["changes"], 0)
        self.assertIsNone(quiet["snapshotId"])
        # phone-side edits
        self.fx.execute("UPDATE contact SET remark='王🙂Ａ 读书会', flag=3 WHERE username='wxid_a'")
        self.fx.execute("UPDATE contact SET flag=flag|512, description='新描述' WHERE username='wxid_c'")
        relabelled = pb_int(8, 30) + pb_int(41, ADD_B) + pb_len(30, "2")
        self.fx.execute("UPDATE contact SET extra_buffer=? WHERE username='wxid_b'", (relabelled,))
        self.fx.execute("UPDATE contact SET local_type=3, flag=0 WHERE username='wxid_d'")
        self.fx.execute("INSERT INTO contact VALUES(10,'wxid_new',1,'',3,0,0,'','','','Newbie','','',0,'',?)",
                        (pb_int(8, 30) + pb_int(41, NOW - 300),))
        result = AC.changes(self.db, {"refresh": "1"})
        kinds = {(c["username"], c["kind"]) for c in result["data"]}
        self.assertEqual(kinds, {
            ("wxid_a", "remark"), ("wxid_a", "pinned"), ("wxid_b", "labels"),
            ("wxid_c", "muted"), ("wxid_c", "description"), ("wxid_d", "friend_removed"),
            ("wxid_new", "friend_added"),
        })
        by = {(c["username"], c["kind"]): c for c in result["data"]}
        self.assertEqual(by[("wxid_a", "remark")]["before"], "王🙂Ａ，读书会")
        self.assertEqual(by[("wxid_a", "remark")]["after"], "王🙂Ａ 读书会")
        self.assertEqual(by[("wxid_a", "pinned")]["before"], True)
        self.assertEqual(by[("wxid_b", "labels")]["after"], {"ids": [2], "names": ["好友们"]})
        self.assertEqual(by[("wxid_new", "friend_added")]["changedAt"], NOW - 300)
        self.assertEqual(by[("wxid_d", "friend_removed")]["after"]["localType"], 3)
        self.assertEqual(result["refreshed"]["changes"], 7)
        last = result["lastSeq"]
        # cursor paging and filters
        page = AC.changes(self.db, {"refresh": "0", "limit": 2})
        self.assertTrue(page["hasMore"])
        rest = AC.changes(self.db, {"refresh": "0", "afterSeq": page["nextAfterSeq"]})
        self.assertEqual(len(page["data"]) + len(rest["data"]), 7)
        self.assertEqual(AC.changes(self.db, {"refresh": "0", "afterSeq": last})["count"], 0)
        only = AC.changes(self.db, {"refresh": "0", "kinds": "friend_added,friend_removed"})
        self.assertEqual(only["count"], 2)
        self.assertEqual(AC.changes(self.db, {"refresh": "0", "username": "wxid_c"})["count"], 2)
        self.assertEqual(AC.changes(self.db, {"refresh": "0", "since": "2999-01-01T00:00:00Z"})["count"], 0)
        with self.assertRaises(ValueError):
            AC.changes(self.db, {"kinds": "deleted_everything"})
        # refresh=auto respects maxAgeSeconds
        fresh = AC.changes(self.db, {"maxAgeSeconds": 3600})
        self.assertIsNone(fresh["refreshed"])
        self.assertTrue(fresh["complete"])

    def test_snapshot_refuses_suspicious_shrink(self):
        AC.snapshot(self.db, {})
        conn = sqlite3.connect(self.fx.contact)
        for i in range(60):
            conn.execute("INSERT INTO contact(id, username, local_type, flag, verify_flag, nick_name) "
                         "VALUES(?,?,1,3,0,?)", (100 + i, f"wxid_bulk{i:02d}", f"bulk{i}"))
        conn.commit()
        AC.snapshot(self.db, {})
        conn.execute("UPDATE contact SET local_type=3 WHERE username LIKE 'wxid_bulk%'")
        conn.commit()
        conn.close()
        refused = AC.snapshot(self.db, {})
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["error"], "suspicious_shrink")
        self.assertEqual(AC.changes(self.db, {"refresh": "0", "kinds": "friend_removed"})["count"], 0)
        forced = AC.snapshot(self.db, {"force": "1"})
        self.assertEqual(forced["changes"], 60)

    # -- GW18 ------------------------------------------------------------
    def test_origin_from_extra_buffer_and_greeting(self):
        a = AC.origin(self.db, {"username": "wxid_a"})
        self.assertEqual(a["addedAt"], ADD_A)
        self.assertTrue(a["addedAtConsistent"])
        self.assertEqual(a["scene"], {"code": 14, "label": "群聊"})
        self.assertEqual(a["initiator"], "peer")
        self.assertEqual(a["verifyMessage"], "我是群聊“读书会”的小A\n你好")
        # two groups are called 读书会 -> name only, no guessed chatId
        self.assertEqual(a["sourceGroup"], {"name": "读书会", "chatId": None, "matches": 2,
                                            "source": "verify-message"})
        b = AC.origin(self.db, {"username": "wxid_b"})
        self.assertEqual(b["initiator"], "self")
        self.assertEqual(b["initiatorSource"], "system:peer_accepted_my_request+greeting-sender")
        self.assertFalse(b["initiatorConflict"])
        self.assertEqual(b["scene"], {"code": 30, "label": "扫一扫"})
        self.assertIsNone(b["sourceGroup"])
        c = AC.origin(self.db, {"username": "wxid_c"})
        self.assertEqual(c["scene"], {"code": 81, "label": None})   # unknown code: raw only
        self.assertEqual(c["initiator"], "self")                    # peer's auto "I've accepted"
        self.assertEqual(c["initiatorSource"], "auto-accept-message")
        self.assertIsNone(c["verifyMessage"])
        self.assertTrue(c["addedAtConsistent"])
        d = AC.origin(self.db, {"username": "wxid_d"})                # unparsable buffer
        self.assertIsNone(d["addedAt"])
        self.assertIsNone(d["scene"])
        with self.assertRaises(LookupError):
            AC.origin(self.db, {"username": "wxid_nobody"})
        with self.assertRaises(ValueError):
            AC.origin(self.db, {"username": "a b"})
        self.fx.execute("UPDATE contact SET nick_name='读书会二群' WHERE username='room2@chatroom'")
        resolved = AC.origin(self.db, {"username": "wxid_a"})
        self.assertEqual(resolved["sourceGroup"]["chatId"], "room1@chatroom")

    def test_origin_conflicting_evidence_gives_null(self):
        conn = sqlite3.connect(self.fx.shards[1])
        conn.execute(f'INSERT INTO "{AR.table_name("wxid_b")}" VALUES(3,3,1,?,2,?,NULL,?)',
                     ((ADD_B + 2) * 1000 + 3, ADD_B + 2, "I've accepted your friend request. Now let's chat!"))
        conn.commit()
        conn.close()
        b = AC.origin(self.db, {"username": "wxid_b"})
        self.assertIsNone(b["initiator"])
        self.assertTrue(b["initiatorConflict"])

    def test_origins_batch_newest_first(self):
        result = AC.origins(self.db, {"addedSince": utc(2026, 1, 1)})
        self.assertEqual([d["username"] for d in result["data"]], ["wxid_a", "wxid_b"])
        self.assertEqual(result["summary"]["withVerifyMessage"], 2)
        self.assertEqual(result["summary"]["scenes"], {"14": 1, "30": 1})
        listed = AC.origins(self.db, {"usernames": "wxid_c,wxid_zzz"})
        self.assertEqual(listed["missing"], ["wxid_zzz"])

    # -- plumbing --------------------------------------------------------
    def test_normalize_and_run(self):
        self.assertEqual(set(AC.OPERATIONS), set(AC.TIMEOUTS))
        payload = AC.normalize("agentx_people_page", {"limit": "50", "cursor": "", "friendsOnly": "1"})
        self.assertEqual(payload["limit"], 50)
        self.assertEqual(AC.normalize("agentx_people_page", payload), payload)  # idempotent
        for op, bad in (("agentx_people_page", {"limit": "0"}),
                        ("agentx_people_page", {"limit": "abc"}),
                        ("agentx_contacts_export", {"scope": "everything"}),
                        ("agentx_contacts_changes", {"since": "yesterday"}),
                        ("agentx_contacts_origin", {}),
                        ("nope", {})):
            with self.assertRaises(ValueError, msg=op):
                AC.normalize(op, bad)
        result = AC.run(self.db, "agentx_contacts_origin", {"username": "wxid_b"})
        self.assertEqual(result["username"], "wxid_b")

    def test_decoders(self):
        self.assertEqual(AC.decode_phones(pb_int(1, 2) + pb_len(2, pb_len(1, "+44 7700 900123"))
                                          + pb_len(2, pb_len(1, "13800138000"))),
                         ["+44 7700 900123", "13800138000"])
        self.assertIsNone(AC.decode_phones(pb_len(2, pb_len(1, "call me"))))
        self.assertEqual(AC.mask_phone("13800138000"), "138****8000")
        self.assertEqual(AC.decode_extra(b"\xff", {})["labelIds"], None)
        self.assertEqual(AC.decode_extra(b"", {})["phones"], [])


class ContactsWatcherTests(unittest.TestCase):
    def make(self, results, busy=False, ready=True):
        calls = []
        clock = [1000.0]

        def worker(op, payload, timeout):
            calls.append((op, payload, timeout))
            item = results.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        watcher = AC.ContactsWatcher(worker, {"contactsSnapshotIntervalSeconds": 120},
                                     is_busy=lambda: busy, is_ready=lambda: ready,
                                     clock=lambda: clock[0], wall=lambda: 5000)
        return watcher, calls, clock

    def test_tick_ok_busy_and_backoff(self):
        watcher, calls, clock = self.make([{"ok": True, "changes": 2, "lastSeq": 9},
                                           RuntimeError("bridge timed out"),
                                           {"ok": False, "error": "suspicious_shrink"}])
        self.assertEqual(watcher.tick(), "ok")
        self.assertEqual(calls[0], ("agentx_contacts_snapshot", {"trigger": "watcher"}, 60))
        self.assertEqual(watcher.next_due, 1120.0)
        self.assertEqual(watcher.tick(), "error")
        self.assertEqual(watcher.failures, 1)
        self.assertEqual(watcher.next_due, 1030.0)
        self.assertEqual(watcher.tick(), "shrink")
        self.assertEqual(watcher.status()["lastError"], "suspicious_shrink")
        busy, busy_calls, _ = self.make([], busy=True)
        self.assertEqual(busy.tick(), "busy")
        self.assertEqual(busy_calls, [])
        self.assertEqual(busy.status()["skippedBusy"], 1)
        idle, idle_calls, _ = self.make([], ready=False)
        self.assertEqual(idle.tick(), "not_ready")
        self.assertEqual(idle_calls, [])

    def test_thread_start_stop(self):
        ran = threading.Event()

        def worker(op, payload, timeout):
            ran.set()
            return {"ok": True}

        watcher = AC.ContactsWatcher(worker, {"contactsSnapshotIntervalSeconds": 60})
        watcher.start()
        watcher.next_due = 0  # due now
        self.assertTrue(ran.wait(300))
        started = time.monotonic()
        watcher.stop()
        self.assertLess(time.monotonic() - started, 6)
        self.assertFalse(watcher.status()["running"])
        disabled = AC.ContactsWatcher(worker, {"contactsSnapshotEnabled": False})
        self.assertFalse(disabled.start())


if __name__ == "__main__":
    unittest.main()
