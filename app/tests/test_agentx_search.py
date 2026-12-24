"""Unit tests for agentx_search (GW15 indexed message search), 2026-10-27.

Pure logic against small synthetic profiles in a temp dir; never touches the
live profile.  Run with WECHAT_GATEWAY_HOME pointing at a temp directory.
"""

import hashlib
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
if not os.environ.get("WECHAT_GATEWAY_HOME"):
    os.environ["WECHAT_GATEWAY_HOME"] = tempfile.mkdtemp(prefix="agentx-search-home-")

import agentx_search as ax  # noqa: E402
import bridge_worker  # noqa: E402,F401  (legacy fallback path)

NOW = int(time.time())
H = 3600
D = 86400
ME = "wxid_self"
MSG_SCHEMA = (
    "local_id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER, local_type INTEGER, "
    "sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER, status INTEGER, "
    "upload_status INTEGER, download_status INTEGER, server_seq INTEGER, origin_source INTEGER, "
    "source TEXT, message_content TEXT, compress_content TEXT, packed_info_data BLOB"
)


def tbl(user):
    return "Msg_" + hashlib.md5(user.encode()).hexdigest()


def pb_key(field, wire):
    value = (field << 3) | wire
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def pb_len(field, data):
    data = data.encode() if isinstance(data, str) else data
    return pb_key(field, 2) + bytes([len(data)]) + data


QUOTE = ("<msg><appmsg><title>收到，押金下周退</title><type>57</type><refermsg><type>1</type>"
         "<content>押金什么时候退</content></refermsg></appmsg></msg>")
FILE = "<msg><appmsg><title>租房合同final.pdf</title><des></des><type>6</type></appmsg></msg>"
RECORD = ("<msg><appmsg><title>群聊的聊天记录</title><des>Bob: 明天开会</des><type>19</type>"
          "<recorditem>&lt;recordinfo&gt;&lt;datalist&gt;&lt;dataitem&gt;&lt;datadesc&gt;"
          "讨论押金和水电费&lt;/datadesc&gt;&lt;/dataitem&gt;&lt;/datalist&gt;&lt;/recordinfo&gt;"
          "</recorditem></appmsg></msg>")
LOCATION = '<msg><location x="1" y="2" label="ExampleCity AB1" poiname="Example Hall" /></msg>'


class Profile:
    """A two-shard synthetic Weixin profile with the real Msg_ schema."""

    def __init__(self, base):
        self.base = pathlib.Path(base)
        self.files = {}
        self._contacts()
        # older shard: message_1
        self.shard("message\\message_1.db", NOW - 400 * D, {1: ME, 2: "wxid_peer", 3: "wxid_bob"}, {
            "wxid_peer": [
                (1, 2, NOW - 100 * D, "押金什么时候退"),
                (1, 1, NOW - 99 * D, "下周一就退押金"),
                (3, 2, NOW - 98 * D, "<img/>"),
            ],
            "123@chatroom": [
                (1, 3, NOW - 50 * D, "wxid_bob:\n明天开会别忘了"),
                (1, 1, NOW - 49 * D, "好的 hello world"),
            ],
        })
        # newest shard: message_0 (Weixin writes here)
        self.shard("message\\message_0.db", NOW - 30 * D, {7: ME, 8: "wxid_peer", 9: "wxid_bob", 10: "wxid_carol"}, {
            "wxid_peer": [
                (1, 8, NOW - 10 * D, "房东说押金要扣一点"),
                (1, 7, NOW - 9 * D, "HELLO there"),
                (49 | (57 << 32), 8, NOW - 8 * D, QUOTE),
                (49 | (6 << 32), 7, NOW - 7 * D, FILE),
                (48, 8, NOW - 6 * D, LOCATION),
                (10000, 0, NOW - 5 * D, "你撤回了一条消息"),
            ],
            "123@chatroom": [
                (49 | (19 << 32), 9, NOW - 4 * D, "wxid_bob:\n" + RECORD),
                (1, 10, NOW - 3 * D, "wxid_carol:\n周四交押金"),
                (1, 7, NOW - 2 * D, "收到"),
            ],
            "wxid_carol": [(1, 10, NOW - 1 * D, "论文初稿发你了")],
        })
        self.db = FakeDB(self.files)

    def _contacts(self):
        path = self.base / "contact.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, local_type INTEGER, "
                     "alias TEXT, remark TEXT, nick_name TEXT)")
        conn.executemany("INSERT INTO contact VALUES(?,?,?,?,?,?)", [
            (1, ME, 1, "me", "", "示例用户"),
            (2, "wxid_peer", 1, "peeralias", "家人甲", "Casey"),
            (3, "wxid_bob", 3, "", "", "Bob"),
            (4, "wxid_carol", 1, "", "卡罗", "Carol"),
            (5, "123@chatroom", 2, "", "", "Work group"),
        ])
        conn.execute("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, owner TEXT, ext_buffer BLOB)")
        ext = pb_len(1, pb_len(1, "wxid_bob") + pb_len(2, "小鲍")) + pb_len(1, pb_len(1, ME) + pb_len(2, "小示"))
        conn.execute("INSERT INTO chat_room VALUES(10, '123@chatroom', 'wxid_bob', ?)", (ext,))
        conn.execute("CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER)")
        conn.executemany("INSERT INTO chatroom_member VALUES(?,?)", [(10, 1), (10, 3), (10, 4)])
        conn.commit()
        conn.close()
        self.files["contact\\contact.db"] = path

    def shard(self, rel, start, name2id, chats):
        path = self.base / rel.split("\\")[-1]
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE TimeStamp (timestamp INTEGER)")
        conn.execute("INSERT INTO TimeStamp VALUES(?)", (start,))
        conn.execute("CREATE TABLE Name2Id (user_name TEXT, is_session INTEGER)")
        conn.executemany("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?,?,0)", name2id.items())
        for user, rows in chats.items():
            conn.execute(f'CREATE TABLE "{tbl(user)}" ({MSG_SCHEMA})')
            for i, (ltype, sender, ct, content) in enumerate(rows):
                conn.execute(
                    f'INSERT INTO "{tbl(user)}"(local_type, sort_seq, real_sender_id, create_time, message_content) '
                    "VALUES(?,?,?,?,?)", (ltype, ct * 1000 + i, sender, ct, content))
        conn.commit()
        conn.close()
        self.files[rel] = path

    def execute(self, rel, sql, params=()):
        conn = sqlite3.connect(self.files[rel])
        conn.execute(sql, params)
        conn.commit()
        conn.close()
        stamp = time.time() + 5
        os.utime(self.files[rel], (stamp, stamp))

    def add(self, rel, user, ltype, sender_id, create_time, content):
        self.execute(rel, f'INSERT INTO "{tbl(user)}"(local_type, sort_seq, real_sender_id, create_time, '
                          "message_content) VALUES(?,?,?,?,?)",
                     (ltype, create_time * 1000 + 999, sender_id, create_time, content))

    def all_rows(self):
        """(chat, shard, local_id, text) for every source row, via ax.extract (brute force)."""
        names = {}
        conn = sqlite3.connect(self.files["contact\\contact.db"])
        for (user,) in conn.execute("SELECT username FROM contact"):
            names[tbl(user)] = user
        conn.close()
        out = []
        for rel in self.db._message_dbs():
            conn = sqlite3.connect(self.files[rel])
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'Msg_%'")]
            for table in tables:
                chat = names.get(table, table)
                for local_id, ltype, content in conn.execute(
                        f'SELECT local_id, local_type, message_content FROM "{table}"'):
                    _, text, _ = ax.extract(ltype, ax.decode_text(content), ax.is_group(chat))
                    out.append((chat, ax.shard_number(rel), local_id, text))
            conn.close()
        return out


class FakeDB:
    wxid = ME
    unkeyed = []

    def __init__(self, files):
        self.files = files

    @property
    def _db_files(self):
        return [(rel, str(path), 0) for rel, path in self.files.items()]

    def _message_dbs(self):
        return sorted(rel for rel in self.files if rel.startswith("message"))

    def _db_path(self, rel):
        return str(self.files[rel])

    def _open(self, rel):
        conn = sqlite3.connect(self.files[rel])
        conn.row_factory = sqlite3.Row
        return conn

    def _msg_type_name(self, local_type):
        return {1: "文本", 3: "图片", 48: "位置", 49: "文件/链接/卡片", 10000: "系统消息"}.get(
            local_type & 0xFFFF, local_type)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self._tmp.name) / "home"
        (self.home / "state").mkdir(parents=True)
        self._env = mock.patch.dict(os.environ, {"WECHAT_GATEWAY_HOME": str(self.home)})
        self._env.start()
        self.profile = Profile(pathlib.Path(self._tmp.name))
        self.db = self.profile.db

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def build(self):
        result = ax.index_step(self.db, {"budgetSeconds": 30})
        self.assertTrue(result["ready"], result)
        return result

    def q(self, **payload):
        result = ax.query(payload)
        self.assertIsNotNone(result)
        return result

    @staticmethod
    def keys(result):
        return {(item["chatId"], item["shard"], item["localId"]) for item in result["data"]}


class GatewaySentExclusionTests(Base):
    """GW15 (fix 2026-10-28): the assistant's filehelper pushes never surface."""

    def test_pushes_excluded_from_hits_context_and_totals(self):
        path = self.profile.files["message\\message_0.db"]
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(11, 'filehelper', 0)")
        conn.execute(f'CREATE TABLE "{tbl("filehelper")}" ({MSG_SCHEMA})')
        texts = [(NOW - 300, "待回3｜押金到期 推送"), (NOW - 200, "我的笔记 押金收据在抽屉"),
                 (NOW - 100, "另一条推送 押金退了吗"), (NOW - 50, "我又记了一条")]
        for i, (ct, text) in enumerate(texts):
            conn.execute(f'INSERT INTO "{tbl("filehelper")}"(local_type, sort_seq, real_sender_id, '
                         "create_time, message_content) VALUES(1,?,7,?,?)", (ct * 1000 + i, ct, text))
        conn.commit()
        conn.close()
        self.build()
        digest = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731
        sent = {digest(texts[0][1]): [(NOW - 420, NOW + 300)],
                digest(texts[2][1]): [(NOW - 220, NOW + 500)],
                digest(texts[3][1]): [(NOW - 9999, NOW - 9000)]}  # same text, other time: kept
        plain = ax.query({"q": "押金", "chatId": "filehelper", "context": 2})
        self.assertEqual(plain["totalMatches"], 3)
        result = ax.query({"q": "押金", "chatId": "filehelper", "context": 2}, exclude_sent=sent)
        self.assertEqual([item["text"] for item in result["data"]], ["我的笔记 押金收据在抽屉"])
        self.assertEqual(result["totalMatches"], 1)
        self.assertEqual(result["gatewaySentRowsExcluded"], 2)
        context = result["data"][0]["context"]
        shown = [c["text"] for c in context["before"] + context["after"]]
        self.assertEqual(shown, ["我又记了一条"])
        listing = ax.query({"chatId": "filehelper", "context": 1}, exclude_sent=sent)
        self.assertEqual(listing["totalMatches"], 2)
        conn = sqlite3.connect(ax.index_path())
        try:
            self.assertEqual(ax.gateway_sent_ids(conn, set()), [])
        finally:
            conn.close()


class ExtractTests(unittest.TestCase):
    def test_variants(self):
        self.assertEqual(ax.extract(1, "wxid_a:\nhi there", True), ("wxid_a", "hi there", 0))
        self.assertEqual(ax.extract(1, "plain", False), ("", "plain", 0))
        _, text, sub = ax.extract(49 | (57 << 32), QUOTE, False)
        self.assertEqual(sub, 57)
        self.assertEqual(text.split("\n"), ["收到，押金下周退", "押金什么时候退"])
        self.assertEqual(ax.extract(49, FILE, False)[1:], ("租房合同final.pdf", 6))
        _, text, sub = ax.extract(49 | (19 << 32), RECORD, False)
        self.assertEqual(sub, 19)
        self.assertIn("讨论押金和水电费", text)
        self.assertIn("Bob: 明天开会", text)
        self.assertEqual(ax.extract(48, LOCATION, False)[1], "Example Hall ExampleCity AB1")
        self.assertEqual(ax.extract(3, "<img/>", False)[1], "")
        self.assertEqual(ax.extract(10000, '<a href="x">张三</a>加入了群聊', False)[1], "张三加入了群聊")
        self.assertEqual(ax.display_text(49 | (6 << 32), 6, "a.pdf"), "[文件] a.pdf")
        self.assertEqual(ax.display_text(3, 0, ""), "[图片]")
        self.assertEqual(ax.kind_of(49 | (57 << 32), 57), "quote")

    def test_parse_terms(self):
        self.assertEqual(ax.parse_terms(' 押金  "hello world" x '), ["押金", "hello world", "x"])
        with self.assertRaises(ValueError):
            ax.parse_terms(" ".join("t%d" % i for i in range(9)))


class BuildAndQueryTests(Base):
    def test_build_counts_and_status(self):
        missing = ax.index_status()
        self.assertEqual(missing["state"], "missing")
        result = self.build()
        self.assertEqual(result["rows"], len(self.profile.all_rows()))
        self.assertEqual(result["shards"], {"known": 2, "synced": 2})
        self.assertEqual(result["step"]["writeShard"], "message\\message_0.db")
        again = ax.index_step(self.db, {})
        self.assertEqual(again["step"]["rowsAdded"], 0)
        self.assertEqual(sorted(again["step"]["shardsSkipped"]), [0, 1])
        self.assertTrue(ax.status(None, {})["ready"])

    def test_long_term_uses_fts_and_context_crosses_shards(self):
        self.build()
        result = self.q(q="房东说押金", context=2)
        self.assertEqual(result["engine"], "fts5-trigram")
        self.assertEqual(result["count"], 1)
        hit = result["data"][0]
        self.assertEqual(hit["chatId"], "wxid_peer")
        self.assertEqual(hit["chatName"], "家人甲")
        self.assertEqual(hit["senderName"], "家人甲")
        self.assertFalse(hit["fromSelf"])
        self.assertEqual(hit["shard"], "message_0")
        before = hit["context"]["before"]
        self.assertEqual([c["shard"] for c in before], ["message_1", "message_1"])
        self.assertEqual(before[0]["senderName"], "我")
        self.assertEqual(before[1]["text"], "[图片]")
        self.assertEqual([c["text"] for c in hit["context"]["after"]], ["HELLO there", "收到，押金下周退"])
        self.assertTrue(result["complete"])

    def test_two_character_query_scans(self):
        self.build()
        result = self.q(q="押金", limit=200)
        self.assertEqual(result["engine"], "like-scan")
        texts = [item["content"] for item in result["data"]]
        self.assertEqual(result["totalMatches"], 6)
        self.assertTrue(any("讨论押金和水电费" in t for t in texts))  # chat record item
        self.assertTrue(any(t.startswith("收到，押金下周退") for t in texts))  # quote
        times = [item["time"] for item in result["data"]]
        self.assertEqual(times, sorted(times, reverse=True))
        mixed = self.q(q="押金 什么时候")
        self.assertEqual(mixed["engine"], "fts5-trigram+like")
        self.assertEqual(mixed["totalMatches"], 2)  # original + quote of it

    def test_case_insensitive_and_phrase(self):
        self.build()
        self.assertEqual(self.q(q="hello")["totalMatches"], 2)
        self.assertEqual(self.q(q='"hello world"')["totalMatches"], 1)
        self.assertEqual(self.q(q="Final.PDF")["data"][0]["kind"], "file")
        self.assertEqual(self.q(q="example hall")["data"][0]["kind"], "location")

    def test_filters(self):
        self.build()
        self.assertEqual(self.q(q="押金", chatId="123@chatroom")["totalMatches"], 2)
        self.assertEqual(self.q(q="押金", chatId="wxid_peer,123@chatroom")["totalMatches"], 6)
        self.assertEqual(self.q(q="押金", sender="家人甲")["totalMatches"], 3)
        self.assertEqual(self.q(q="押金", sender="wxid_peer")["totalMatches"], 3)
        self.assertEqual(self.q(q="押金", sender="self")["totalMatches"], 1)
        self.assertEqual(self.q(q="押金", fromSelf="1")["totalMatches"], 1)
        self.assertEqual(self.q(q="押金", fromSelf="0")["totalMatches"], 5)
        self.assertEqual(self.q(q="押金", since=NOW - 20 * D)["totalMatches"], 4)
        self.assertEqual(self.q(q="押金", until=NOW - 20 * D)["totalMatches"], 2)
        self.assertEqual(self.q(q="押金", days=5)["totalMatches"], 2)
        self.assertEqual(self.q(q="押金", types="quote")["totalMatches"], 1)
        self.assertEqual(self.q(q="押金", types="text")["totalMatches"], 4)
        self.assertEqual(self.q(q="押金", types="record,quote")["totalMatches"], 2)
        files = self.q(types="file")
        self.assertEqual(files["engine"], "filter-scan")
        self.assertEqual(files["data"][0]["content"], "租房合同final.pdf")
        self.assertEqual(self.q(sender="卡罗")["totalMatches"], 2)
        self.assertEqual(self.q(q="押金", sender="nobody")["totalMatches"], 0)

    def test_group_sender_display(self):
        self.build()
        record = self.q(q="水电费")["data"][0]
        self.assertEqual(record["sender"], "wxid_bob")
        self.assertEqual(record["senderName"], "小鲍")  # group nickname, no remark
        self.assertEqual(record["chatName"], "Work group")
        self.assertTrue(record["isGroup"])
        carol = self.q(q="周四交押金")["data"][0]
        self.assertEqual(carol["senderName"], "卡罗")  # remark beats group nickname
        self.assertEqual(self.q(sender="小鲍")["totalMatches"], 2)

    def test_paging(self):
        self.build()
        first = self.q(q="押金", limit=2, context=0)
        second = self.q(q="押金", limit=2, offset=2, context=0)
        self.assertTrue(first["hasMore"])
        self.assertEqual(first["nextOffset"], 2)
        self.assertNotIn("context", first["data"][0])
        self.assertGreater(first["data"][-1]["time"], second["data"][0]["time"])

    def test_validation(self):
        self.build()
        for bad in ({}, {"q": "x", "types": "bogus"}, {"q": "x", "chatId": "../x"},
                    {"q": "x", "since": 10, "until": 5}, {"q": "x", "limit": 0},
                    {"q": "x", "context": 9}, {"q": "x" * 101}):
            with self.assertRaises(ValueError, msg=bad):
                ax.query(bad)

    def test_recall_matches_brute_force(self):
        self.build()
        rows = self.profile.all_rows()
        for term in ("押金", "hello", "开会", "论文初稿", "pdf", "水电", "退", "ExampleCity", "撤回"):
            expected = {(c, f"message_{s}", l) for c, s, l, t in rows if term.casefold() in t.casefold()}
            got = self.keys(self.q(q=term, limit=200, context=0))
            self.assertEqual(got, expected, term)


class IncrementalTests(Base):
    def test_new_rows_become_searchable(self):
        self.build()
        self.profile.add("message\\message_0.db", "wxid_peer", 1, 8, NOW - 30, "新消息：周五见面聊押金")
        self.profile.add("message\\message_0.db", "wxid_carol", 1, 7, NOW - 20, "好的周五")
        step = ax.index_step(self.db, {})
        self.assertEqual(step["step"]["rowsAdded"], 2)
        self.assertEqual(step["step"]["shardsSkipped"], [1])
        self.assertEqual(self.q(q="周五见面")["data"][0]["senderName"], "家人甲")
        self.assertEqual(self.q(q="周五", fromSelf=1)["data"][0]["chatId"], "wxid_carol")

    def test_new_chat_table_and_new_shard(self):
        self.build()
        self.profile.execute("message\\message_0.db", f'CREATE TABLE "{tbl("wxid_dave")}" ({MSG_SCHEMA})')
        self.profile.add("message\\message_0.db", "wxid_dave", 1, 7, NOW - 10, "first message to dave")
        self.profile.shard("message\\message_2.db", NOW - 800 * D, {1: "wxid_peer"},
                           {"wxid_peer": [(1, 1, NOW - 500 * D, "very old message")]})
        step = ax.index_step(self.db, {})
        self.assertEqual(step["shards"], {"known": 3, "synced": 3})
        hit = self.q(q="message to dave")["data"][0]
        self.assertEqual(hit["chatId"], f"Msg_{hashlib.md5(b'wxid_dave').hexdigest()}")
        self.assertTrue(hit["fromSelf"])
        self.assertEqual(self.q(q="very old")["data"][0]["shard"], "message_2")

    def test_deleted_rows_reindex_table(self):
        self.build()
        self.profile.execute("message\\message_0.db",
                             f'DELETE FROM "{tbl("wxid_peer")}" WHERE message_content=?', ("房东说押金要扣一点",))
        step = ax.index_step(self.db, {})
        self.assertGreaterEqual(step["step"]["tablesReindexed"], 1)
        self.assertEqual(self.q(q="房东说")["totalMatches"], 0)
        self.assertEqual(step["rows"], len(self.profile.all_rows()))
        self.assertEqual(self.q(q="HELLO there")["totalMatches"], 1)

    def test_recall_of_recent_row_is_updated(self):
        self.build()
        # Only rows from the last HOT_WINDOW_SECONDS are read again, so this one
        # is dated from now: NOW is when the file was loaded, which can be longer
        # ago than that in a slow full run.
        self.profile.add("message\\message_0.db", "wxid_peer", 1, 8, int(time.time()) - 60, "这条马上撤回")
        ax.index_step(self.db, {})
        self.assertEqual(self.q(q="马上撤回")["totalMatches"], 1)
        self.profile.execute("message\\message_0.db",
                             f'UPDATE "{tbl("wxid_peer")}" SET local_type=10000, message_content=? '
                             "WHERE message_content=?", ("对方撤回了一条消息", "这条马上撤回"))
        step = ax.index_step(self.db, {})
        self.assertEqual(step["step"]["rowsUpdated"], 1)
        self.assertEqual(self.q(q="马上撤回")["totalMatches"], 0)
        self.assertEqual(self.q(q="对方撤回")["data"][0]["kind"], "system")

    def test_resume_after_budget_runs_out(self):
        calls = {"n": 0}

        def over(budget):
            calls["n"] += 1
            return calls["n"] % 4 == 0

        with mock.patch.object(ax, "BATCH_ROWS", 2), mock.patch.object(ax._Budget, "over", over):
            states = []
            for _ in range(60):
                result = ax.index_step(self.db, {})
                states.append(result["state"])
                if result["ready"]:
                    break
        self.assertIn("building", states)
        self.assertEqual(states[-1], "ready")
        conn = sqlite3.connect(ax.index_path())
        self.assertEqual(conn.execute("SELECT count(*) FROM msg").fetchone()[0], len(self.profile.all_rows()))
        conn.close()
        self.assertEqual(self.q(q="押金", limit=200)["totalMatches"], 6)

    def test_rebuild_and_schema_change(self):
        self.build()
        conn = sqlite3.connect(ax.index_path())
        conn.execute("UPDATE meta SET v='0' WHERE k='schema'")
        conn.commit()
        conn.close()
        self.assertIsNone(ax.query({"q": "押金"}))  # old schema is never served
        rebuilt = ax.index_step(self.db, {"budgetSeconds": 30})
        self.assertTrue(rebuilt["ready"])
        self.assertEqual(rebuilt["step"]["rowsAdded"], len(self.profile.all_rows()))
        again = ax.index_step(self.db, {"rebuild": "1", "budgetSeconds": 30})
        self.assertEqual(again["step"]["rowsAdded"], len(self.profile.all_rows()))


class FallbackAndHookTests(Base):
    def test_legacy_scan_while_building(self):
        result = ax.search(self.db, {"q": "押金"})
        self.assertEqual(result["engine"], "legacy-scan")
        self.assertFalse(result["complete"])
        self.assertEqual(result["index"]["state"], "missing")
        # legacy window = last 30 days -> only the message_0 rows
        self.assertEqual(result["count"], 4)
        mine = ax.search(self.db, {"q": "押金", "fromSelf": "0", "types": "text"})
        self.assertEqual(mine["count"], 2)
        with self.assertRaises(ValueError):
            ax.search(self.db, {"types": "file"})
        self.build()
        indexed = ax.search(self.db, {"q": "押金"})
        self.assertEqual(indexed["engine"], "like-scan")
        self.assertEqual(indexed["count"], 6)
        forced = ax.search(self.db, {"q": "押金", "forceLegacy": "1"})
        self.assertEqual(forced["engine"], "legacy-scan")

    def _indexer(self, busy=lambda: False):
        calls = []

        def run_worker(operation, payload, timeout=90):
            calls.append(operation)
            return {"agentx_search_index": ax.index_step, "agentx_search": ax.search}[operation](self.db, payload)

        archive = type("Archive", (), {"path": self.home / "state" / "wechat-archive.sqlite3"})()
        indexer = ax.SearchIndexer(
            archive, {"search": {"intervalSeconds": 15, "buildChunkSeconds": 1, "buildPauseSeconds": 0.2}},
            run_worker=run_worker, is_busy=busy)
        return indexer, calls

    def test_indexer_builds_then_serves_in_process(self):
        indexer, calls = self._indexer()
        self.assertEqual(indexer.path, ax.index_path())
        before = indexer.search({"q": "押金"})
        self.assertEqual(before["engine"], "legacy-scan")
        indexer.start()
        try:
            deadline = time.time() + 300
            while time.time() < deadline and not indexer.status()["ready"]:
                time.sleep(0.1)
            self.assertTrue(indexer.status()["ready"])
            calls.clear()
            after = indexer.search({"q": "押金"})
            self.assertEqual(after["count"], 6)
            self.assertNotIn("agentx_search", calls)  # answered in-process
            status = indexer.status()
            self.assertTrue(status["indexer"]["running"])
            self.assertGreaterEqual(status["indexer"]["steps"], 1)
            self.assertIn("search", indexer.capabilities())
            deadline = time.time() + 300
            while time.time() < deadline and not indexer.status().get("optimizedAt"):
                time.sleep(0.1)
            self.assertIsNotNone(indexer.status()["optimizedAt"])  # once, outside the worker
        finally:
            indexer.stop()
        self.assertFalse(indexer.status()["indexer"]["running"])

    def test_indexer_waits_while_busy(self):
        indexer, calls = self._indexer(busy=lambda: True)
        indexer.start()
        time.sleep(0.5)
        indexer.stop()
        self.assertEqual([c for c in calls if c == "agentx_search_index"], [])

    def test_indexer_backs_off_on_worker_error(self):
        def failing(operation, payload, timeout=90):
            raise RuntimeError("Timed out waiting for the gateway worker lock")

        indexer = ax.SearchIndexer(None, {}, run_worker=failing, state_dir=self.home / "state")
        indexer.start()
        deadline = time.time() + 300
        while time.time() < deadline and not indexer.status()["indexer"]["failures"]:
            time.sleep(0.05)
        time.sleep(0.3)  # backing off: no second attempt right away
        indexer.stop()
        status = indexer.status()
        self.assertEqual(status["indexer"]["failures"], 1)
        self.assertIn("worker lock", status["indexer"]["lastError"])


if __name__ == "__main__":
    unittest.main()
