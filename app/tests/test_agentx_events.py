"""Unit tests for agentx_events (GW3/GW4/GW5/GW6/GW16).

Synthetic profile: message shards, contact.db, session.db and the gateway
archive are built in a temp dir; WECHAT_GATEWAY_HOME points there, so the
ledger and archive never touch the live state directory.
"""

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import agentx_events as ev  # noqa: E402

ME = "wxid_me0000000001"
ALICE = "wxid_alice0000001"
BOB = "wxid_bob000000001"
ROOM = "11111111111@chatroom"
NOW = 1793100000
MSG_SCHEMA = (
    'CREATE TABLE "{t}"(local_id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER, '
    "local_type INTEGER, sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER, "
    "status INTEGER, upload_status INTEGER, download_status INTEGER, server_seq INTEGER, "
    "origin_source INTEGER, source TEXT, message_content TEXT, compress_content TEXT, "
    "packed_info_data BLOB, WCDB_CT_message_content INTEGER DEFAULT NULL, "
    "WCDB_CT_source INTEGER DEFAULT NULL)"
)


def table(user):
    return "Msg_" + hashlib.md5(user.encode()).hexdigest()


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


def pb_field(number, value):
    if isinstance(value, int):
        return pb_varint(number << 3) + pb_varint(value)
    if isinstance(value, str):
        value = value.encode()
    return pb_varint(number << 3 | 2) + pb_varint(len(value)) + value


def room_ext(members):
    """members: [(wxid, display or None)] -> chat_room.ext_buffer bytes."""
    buf = b""
    for user, display in members:
        entry = pb_field(1, user) + (pb_field(2, display) if display else b"") + pb_field(3, 1)
        entry += pb_field(4, ME)
        buf += pb_field(1, entry)
    return buf + pb_field(3, 500) + pb_field(4, 0)


class FakeDB:
    def __init__(self, root: Path, me=ME):
        self.root = root
        self.wxid = me
        self.unkeyed = []
        self._db_files = []
        self.shards = []
        for name in ("message_0", "message_1"):
            self._add(f"message\\{name}.db", root / f"{name}.db")
            self.shards.append(f"message\\{name}.db")
        self._add("contact\\contact.db", root / "contact.db")
        self._add("session\\session.db", root / "session.db")
        self._init()

    def _add(self, rel, path):
        self._db_files.append((rel, str(path), None))

    def path(self, rel):
        return next(path for r, path, _ in self._db_files if r == rel)

    def _message_dbs(self):
        return list(self.shards)

    def _open(self, rel):
        conn = sqlite3.connect(self.path(rel))
        conn.row_factory = sqlite3.Row
        return conn

    def _db_path(self, rel):
        return self.path(rel)

    def _wal_path(self, rel):
        return None

    def raw(self, rel):
        conn = sqlite3.connect(self.path(rel))
        conn.isolation_level = None
        return conn

    def _init(self):
        for index, rel in enumerate(self.shards):
            conn = self.raw(rel)
            conn.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY)")
            conn.execute("CREATE TABLE TimeStamp(timestamp INTEGER)")
            conn.execute("INSERT INTO TimeStamp VALUES(?)", (NOW - 30 * 86400 - index * 365 * 86400,))
            for user in (ME, ALICE, BOB, ROOM, ev.FILEHELPER):
                conn.execute("INSERT INTO Name2Id VALUES(?)", (user,))
            conn.close()
        conn = self.raw("contact\\contact.db")
        conn.executescript(
            "CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT, local_type INTEGER, "
            "alias TEXT, flag INTEGER, verify_flag INTEGER, delete_flag INTEGER, remark TEXT, "
            "nick_name TEXT, quan_pin TEXT, pin_yin_initial TEXT, remark_quan_pin TEXT, "
            "remark_pin_yin_initial TEXT, description TEXT, chat_room_notify INTEGER, "
            "extra_buffer BLOB);"
            "CREATE TABLE contact_label(label_id_ INTEGER, label_name_ TEXT);"
            "CREATE TABLE chat_room(id INTEGER PRIMARY KEY, username TEXT, owner TEXT, ext_buffer BLOB);"
            "CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER);"
        )
        for cid, user, ltype, remark, nick in (
            (1, ME, 1, "", "示例用户"), (2, ALICE, 1, "爱丽丝", "Alice"),
            (3, BOB, 1, "", "Bob"), (4, ROOM, 2, "", "测试群"), (5, ev.FILEHELPER, 1, "", "文件传输助手"),
        ):
            conn.execute(
                "INSERT INTO contact(id, username, local_type, flag, verify_flag, remark, nick_name, "
                "chat_room_notify) VALUES(?, ?, ?, 0, 0, ?, ?, 0)", (cid, user, ltype, remark, nick))
        conn.execute("INSERT INTO chat_room VALUES(1, ?, ?, ?)",
                     (ROOM, ME, room_ext([(ME, "小示"), (ALICE, None), (BOB, "鲍勃群名")])))
        for member in (1, 2, 3):
            conn.execute("INSERT INTO chatroom_member VALUES(1, ?)", (member,))
        conn.close()
        conn = self.raw("session\\session.db")
        conn.execute(
            "CREATE TABLE SessionTable(username TEXT PRIMARY KEY, type INTEGER, unread_count INTEGER, "
            "is_hidden INTEGER, status INTEGER, last_timestamp INTEGER, sort_timestamp INTEGER, "
            "last_msg_locald_id INTEGER, last_msg_type INTEGER, last_msg_sender TEXT)")
        conn.close()

    # -- writers -------------------------------------------------------------
    def ensure_table(self, rel, chat):
        conn = self.raw(rel)
        conn.execute(MSG_SCHEMA.format(t=table(chat)).replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS"))
        conn.close()

    def add(self, chat, sender, content, *, ts, local_type=1, rel="message\\message_0.db",
            sort_seq=None, source=None, server_id=0, origin=2, status=2):
        self.ensure_table(rel, chat)
        conn = self.raw(rel)
        sender_id = conn.execute("SELECT rowid FROM Name2Id WHERE user_name=?", (sender,)).fetchone()[0]
        cur = conn.execute(
            f'INSERT INTO "{table(chat)}"(server_id, local_type, sort_seq, real_sender_id, create_time, '
            "status, origin_source, source, message_content) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (server_id, local_type, sort_seq if sort_seq is not None else ts * 1000, sender_id, ts,
             status, origin, source, content))
        local_id = cur.lastrowid
        conn.close()
        session = self.raw("session\\session.db")
        session.execute(
            "INSERT INTO SessionTable(username, unread_count, is_hidden, last_timestamp, sort_timestamp, "
            "last_msg_locald_id) VALUES(?, 0, 0, ?, ?, ?) ON CONFLICT(username) DO UPDATE SET "
            "last_timestamp=max(last_timestamp, excluded.last_timestamp), "
            "sort_timestamp=excluded.sort_timestamp, last_msg_locald_id=excluded.last_msg_locald_id",
            (chat, ts, ts, local_id))
        session.close()
        return local_id


def appmsg(app_type, title, extra=""):
    return (f'<msg><appmsg appid="" sdkver="0"><title>{title}</title><des></des>'
            f"<type>{app_type}</type>{extra}</appmsg></msg>")


def transfer_xml(paysubtype, transfer_id, payer, receiver, invalid):
    return appmsg(2000, "微信转账", (
        f"<wcpayinfo><paysubtype>{paysubtype}</paysubtype><feedesc>￥88.00</feedesc>"
        f"<transferid><![CDATA[{transfer_id}]]></transferid><invalidtime>{invalid}</invalidtime>"
        f"<begintransfertime>{invalid - 86400}</begintransfertime>"
        f"<payer_username><![CDATA[{payer}]]></payer_username>"
        f"<receiver_username><![CDATA[{receiver}]]></receiver_username></wcpayinfo>"))


def call_xml(status):
    return f'<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg><![CDATA[{status}]]></msg><room_type>1</room_type></VoIPBubbleMsg></voipmsg>'


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / "state").mkdir()
        self.old_env = {k: os.environ.get(k) for k in ("WECHAT_GATEWAY_HOME", "AGENTX_EVENTS_LEDGER")}
        os.environ["WECHAT_GATEWAY_HOME"] = str(self.home)
        os.environ.pop("AGENTX_EVENTS_LEDGER", None)
        profile = self.home / "profile"
        profile.mkdir()
        self.db = FakeDB(profile)

    def tearDown(self):
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def scan(self, **payload):
        payload.setdefault("now", NOW)
        return ev.scan(self.db, payload)

    def read(self, **query):
        conn = ev.open_ledger(ev.ledger_path(), readonly=True)
        try:
            return ev.read_events(conn, ev.parse_event_query(query))
        finally:
            if conn is not None:
                conn.close()

    def archive(self, rows):
        conn = sqlite3.connect(self.home / "state" / "wechat-archive.sqlite3")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS outbound_requests(idempotency_key TEXT PRIMARY KEY, "
            "receiver TEXT, body_sha256 TEXT, status TEXT, result_code INTEGER, created_at TEXT, "
            "completed_at TEXT, updated_at TEXT, detail_json TEXT, attempt_count INTEGER)")
        for index, (receiver, text, ts) in enumerate(rows):
            iso = datetime.fromtimestamp(ts, timezone.utc).isoformat()
            conn.execute("INSERT INTO outbound_requests VALUES(?, ?, ?, 'verified', 200, ?, ?, ?, NULL, 1)",
                         (f"k{index}", receiver, ev.text_sha256(text), iso, iso, iso))
        conn.commit()
        conn.close()


class LedgerTests(Base):
    def test_baseline_then_each_row_exactly_once(self):
        self.db.add(ALICE, ALICE, "old message", ts=NOW - 3600)
        first = self.scan()
        self.assertTrue(first["baseline"])
        self.assertEqual(first["added"], 0)
        self.assertEqual(first["headSeq"], 0)
        for i in range(3):
            self.db.add(ALICE, ALICE if i % 2 == 0 else ME, f"hi {i}", ts=NOW - 60 + i)
        second = self.scan()
        self.assertEqual(second["added"], 3)
        self.assertEqual(second["scannedTables"], 1)
        self.assertEqual(self.scan()["added"], 0)
        page = self.read(afterSeq=0)
        self.assertEqual([e["text"] for e in page["data"]], ["hi 0", "hi 1", "hi 2"])
        self.assertEqual([e["seq"] for e in page["data"]], [1, 2, 3])
        self.assertEqual([e["fromSelf"] for e in page["data"]], [False, True, False])
        self.assertEqual(page["data"][0]["senderName"], "爱丽丝")
        self.assertEqual(page["data"][0]["msgId"], f"{ALICE}/0/2")
        self.assertEqual(page["nextSeq"], 3)
        self.assertEqual(page["headSeq"], 3)

    def test_cursor_survives_restart_and_ledger_id_is_stable(self):
        self.scan()
        self.db.add(BOB, BOB, "a", ts=NOW - 10)
        result = self.scan()
        ledger_id = result["ledgerId"]
        # a "restart": nothing is cached in the module, only the ledger file
        self.db.add(BOB, BOB, "b", ts=NOW - 5)
        again = ev.scan(self.db, {"now": NOW + 5})
        self.assertEqual(again["ledgerId"], ledger_id)
        self.assertEqual(again["added"], 1)
        page = self.read(afterSeq=1)
        self.assertEqual([e["text"] for e in page["data"]], ["b"])
        self.assertEqual(page["data"][0]["seq"], 2)

    def test_new_table_in_known_shard_and_old_shard_rows(self):
        self.db.add(BOB, BOB, "history in old shard", ts=NOW - 400 * 86400, rel="message\\message_1.db")
        self.scan()
        # Bob's first message in the current shard creates a new Msg_ table there
        self.db.add(BOB, BOB, "new year message", ts=NOW - 30)
        result = self.scan()
        self.assertEqual(result["added"], 1)
        self.assertEqual(result["newTables"], 1)
        self.assertEqual(self.read(afterSeq=0)["data"][0]["text"], "new year message")

    def test_duplicate_sort_seq_rows_are_distinct_events(self):
        self.scan()
        self.db.add(ALICE, ALICE, "img1", ts=NOW - 5, local_type=3, sort_seq=(NOW - 5) * 1000)
        self.db.add(ALICE, ALICE, "img2", ts=NOW - 5, local_type=3, sort_seq=(NOW - 5) * 1000)
        self.assertEqual(self.scan()["added"], 2)
        data = self.read(afterSeq=0)["data"]
        self.assertEqual(len({e["msgId"] for e in data}), 2)
        self.assertEqual([e["kind"] for e in data], ["image", "image"])
        self.assertEqual(data[0]["text"], "[图片]")

    def test_max_rows_pages_with_has_more(self):
        self.scan()
        for i in range(5):
            self.db.add(ALICE, ALICE, f"m{i}", ts=NOW - 50 + i)
        first = self.scan(maxRows=2)
        self.assertEqual((first["added"], first["hasMore"]), (2, True))
        second = self.scan()
        self.assertEqual((second["added"], second["hasMore"]), (3, False))
        self.assertEqual([e["text"] for e in self.read(afterSeq=0)["data"]],
                         ["m0", "m1", "m2", "m3", "m4"])

    def test_old_rows_are_suppressed_by_max_lag(self):
        self.scan()
        self.db.add(ALICE, ALICE, "imported", ts=NOW - 30 * 86400)
        self.db.add(ALICE, ALICE, "fresh", ts=NOW - 1)
        result = self.scan()
        self.assertEqual((result["added"], result["suppressedOld"]), (1, 1))
        self.assertEqual(self.read(afterSeq=0)["data"][0]["text"], "fresh")

    def test_recreated_table_bumps_generation(self):
        self.db.add(ALICE, ALICE, "x", ts=NOW - 100)
        self.db.add(ALICE, ALICE, "y", ts=NOW - 99)
        self.scan()
        conn = self.db.raw("message\\message_0.db")
        conn.execute(f'DROP TABLE "{table(ALICE)}"')
        conn.close()
        self.db.add(ALICE, ALICE, "after recreate", ts=NOW - 10)
        result = self.scan()
        self.assertEqual(result["recreatedTables"], 1)
        event = self.read(afterSeq=0)["data"][0]
        self.assertEqual(event["text"], "after recreate")
        self.assertTrue(event["msgId"].endswith("~g1"))

    def test_bootstrap_backfills_recent_hours_without_duplicates(self):
        self.db.add(ALICE, ALICE, "two hours ago", ts=NOW - 7200)
        self.db.add(ALICE, ALICE, "ten minutes ago", ts=NOW - 600)
        result = self.scan(bootstrapHours=1)
        self.assertTrue(result["baseline"])
        self.assertEqual(result["added"], 1)
        self.db.add(ALICE, ALICE, "new", ts=NOW)
        self.assertEqual(self.scan()["added"], 1)
        self.assertEqual([e["text"] for e in self.read(afterSeq=0)["data"]], ["ten minutes ago", "new"])

    def test_account_change_rebaselines_with_new_ledger_id(self):
        first = self.scan()
        self.db.wxid = BOB
        second = self.scan()
        self.assertTrue(second["baseline"])
        self.assertNotEqual(first["ledgerId"], second["ledgerId"])

    def test_read_filters_reset_and_gap(self):
        self.scan()
        self.db.add(ALICE, ALICE, "a1", ts=NOW - 30)
        self.db.add(BOB, BOB, "b1", ts=NOW - 20)
        self.db.add(ALICE, ME, "a2", ts=NOW - 10)
        self.scan()
        page = self.read(afterSeq=0, chatId=ALICE, fromSelf=0)
        self.assertEqual([e["text"] for e in page["data"]], ["a1"])
        self.assertEqual(page["nextSeq"], 3)  # everything up to head considered
        self.assertTrue(self.read(afterSeq=99)["reset"])
        page = self.read(afterSeq=0, limit=1)
        self.assertEqual((page["nextSeq"], page["hasMore"]), (1, True))
        self.assertEqual(self.read()["data"], [])  # no afterSeq: from now on
        # prune everything older than retention -> a stale cursor sees a gap
        self.db.add(BOB, BOB, "b2", ts=NOW + 20 * 86400)
        self.scan(now=NOW + 20 * 86400, retentionDays=14)
        page = self.read(afterSeq=0)
        self.assertTrue(page["gap"])
        self.assertEqual([e["text"] for e in page["data"]], ["b2"])

    def test_query_validation(self):
        for bad in ({"afterSeq": "-1"}, {"afterSeq": "x"}, {"wait": "51"}, {"chatId": "a b"},
                    {"kinds": "text,bogus"}, {"limit": "0"}):
            with self.assertRaises(ValueError):
                ev.parse_event_query(bad)

    def test_events_bridge_op_scans_then_reads(self):
        ev.events(self.db, {"now": NOW})
        self.db.add(ALICE, ALICE, "via op", ts=NOW)
        page = ev.events(self.db, {"afterSeq": "0", "now": NOW})
        self.assertEqual([e["text"] for e in page["data"]], ["via op"])
        self.assertEqual(page["scan"]["added"], 1)


class ParsingTests(Base):
    def test_group_mentions_quotes_and_nicknames(self):
        self.scan()
        self.db.add(ROOM, ALICE, "@小示 在吗", ts=NOW - 50)  # my group nickname, no atuserlist
        self.db.add(ROOM, BOB, "全体注意", ts=NOW - 40,
                    source="<msgsource><atuserlist><![CDATA[notify@all]]></atuserlist></msgsource>")
        self.db.add(ROOM, BOB, "@示例用户 看下", ts=NOW - 30,
                    source=f"<msgsource><atuserlist>{ME},{ALICE}</atuserlist></msgsource>")
        quote = appmsg(57, "同意", (
            f"<refermsg><type>1</type><svrid>777</svrid><fromusr>{ROOM}</fromusr>"
            f"<chatusr>{ME}</chatusr><displayname>小示</displayname><content>周四我讲</content>"
            f"<createtime>{NOW - 100}</createtime></refermsg>"))
        self.db.add(ROOM, ALICE, quote, ts=NOW - 20, local_type=(57 << 32) | 49)
        self.scan()
        data = self.read(afterSeq=0)["data"]
        nick, at_all, at_me, quoted = data
        self.assertTrue(nick["mentionsMe"])
        self.assertEqual(nick["atUserList"], [])
        self.assertTrue(at_all["mentionsAll"])
        self.assertFalse(at_all["mentionsMe"])
        self.assertEqual(at_all["senderName"], "鲍勃群名")  # group nickname beats nick_name
        self.assertEqual(at_me["atUserList"], [ME, ALICE])
        self.assertTrue(at_me["mentionsMe"])
        self.assertEqual(quoted["kind"], "quote")
        self.assertEqual(quoted["text"], "同意")
        self.assertEqual(quoted["quote"]["sender"], ME)
        self.assertTrue(quoted["quote"]["fromSelf"])
        self.assertEqual(quoted["quote"]["text"], "周四我讲")
        self.assertEqual(quoted["quote"]["serverId"], "777")

    def test_calls_transfers_voice_without_amounts(self):
        self.scan()
        self.db.add(ALICE, ALICE, call_xml("Call canceled by caller"), ts=NOW - 40, local_type=50)
        self.db.add(ALICE, ME, call_xml("Duration: 01:38"), ts=NOW - 30, local_type=50)
        self.db.add(ALICE, ALICE, transfer_xml(1, "T1", ALICE, ME, NOW + 3600), ts=NOW - 20,
                    local_type=ev.TRANSFER_LOCAL_TYPE)
        self.db.add(ALICE, ALICE, '<msg><voicemsg voicelength="2850" /></msg>', ts=NOW - 10, local_type=34)
        self.scan()
        missed, done, transfer, voice = self.read(afterSeq=0)["data"]
        self.assertEqual((missed["kind"], missed["call"]["missed"]), ("call", True))
        self.assertEqual((done["call"]["connected"], done["call"]["durationSeconds"]), (True, 98))
        self.assertEqual(transfer["text"], "[转账]")
        self.assertEqual(transfer["transfer"]["expiresAt"], NOW + 3600)
        self.assertNotIn("88", json.dumps(transfer, ensure_ascii=False))
        self.assertEqual((voice["kind"], voice["voiceSeconds"], voice["text"]), ("voice", 3, "[语音] 3秒"))

    def test_closing_phrases(self):
        for text in ("好的", "嗯嗯", "收到！", "OK", "👌", "[OK]", "谢谢", "哈哈哈哈", "Thanks"):
            self.assertTrue(ev.is_closing_phrase(text), text)
        for text in ("好的吗", "在吗", "明天几点？", "好的，我明天下午三点到", "周四你讲吗", ""):
            self.assertFalse(ev.is_closing_phrase(text), text)

    def test_group_nicknames(self):
        result = ev.group_nicknames(self.db, {"chatId": ROOM})
        self.assertEqual(result["myNickname"], "小示")
        names = {m["username"]: m["displayName"] for m in result["data"]}
        self.assertEqual(names, {ME: "小示", ALICE: "", BOB: "鲍勃群名"})
        overview = ev.group_nicknames(self.db, {})
        self.assertEqual(overview["withMyNickname"], 1)
        self.assertEqual(ev.my_group_nicknames(self.db), {ROOM: "小示"})
        broken = room_ext([(ALICE, "ok")]) + pb_field(1, b"\xff\xfe\x01")
        members, failures = ev.decode_room_members(broken)
        self.assertEqual((list(members), failures), ([ALICE], 1))
        with self.assertRaises(ValueError):
            ev.group_nicknames(self.db, {"chatId": ALICE})

    def test_history_enrichment_and_quote_resolution(self):
        target = self.db.add(ROOM, ME, "周四我讲", ts=NOW - 100, server_id=777)
        quote = appmsg(57, "同意", f"<refermsg><type>1</type><svrid>777</svrid><fromusr>{ROOM}</fromusr>"
                                   f"<chatusr>{ME}</chatusr><content>周四我讲</content></refermsg>")
        local = self.db.add(ROOM, ALICE, quote, ts=NOW - 20, local_type=(57 << 32) | 49,
                            source=f"<msgsource><atuserlist>{ME}</atuserlist></msgsource>")
        rows = [{"sort_seq": (NOW - 100) * 1000, "local_id": target},
                {"sort_seq": (NOW - 20) * 1000, "local_id": local}]
        self.assertEqual(ev.enrich_rows(self.db, ROOM, rows), 2)
        self.assertEqual(rows[0]["msgId"], f"{ROOM}/0/{target}")
        self.assertEqual(rows[0]["serverId"], "777")
        self.assertEqual(rows[1]["atUserList"], [ME])
        self.assertTrue(rows[1]["mentionsMe"])
        self.assertEqual(ev.resolve_quotes(self.db, ROOM, rows), 1)
        self.assertEqual(rows[1]["quote"]["seq"], (NOW - 100) * 1000)
        self.assertEqual(rows[1]["quote"]["msgId"], rows[0]["msgId"])


class FilehelperTests(Base):
    def test_commands_exclude_gateway_sends_and_page_by_composite_cursor(self):
        self.db.add(ev.FILEHELPER, ME, "/old", ts=NOW - 500)
        head = ev.filehelper_commands(self.db, {"now": NOW})
        self.assertEqual(head["data"], [])
        cursor = head["nextSeq"]
        self.archive([(ev.FILEHELPER, "/发2 不该执行", NOW - 99),   # gateway sent it
                      (ev.FILEHELPER, "/帮助", NOW - 30 * 86400)])  # same text long ago
        self.db.add(ev.FILEHELPER, ME, "/发2 不该执行", ts=NOW - 95, origin=1)
        self.db.add(ev.FILEHELPER, ME, "／帮助", ts=NOW - 90)
        self.db.add(ev.FILEHELPER, ME, "/帮助", ts=NOW - 80)
        self.db.add(ev.FILEHELPER, ME, "just a note", ts=NOW - 70)
        self.db.add(ev.FILEHELPER, ME, "pic", ts=NOW - 70, local_type=3, sort_seq=(NOW - 70) * 1000)
        self.db.add(ev.FILEHELPER, ME, "/待回", ts=NOW - 70, sort_seq=(NOW - 70) * 1000)  # dup sort_seq
        page = ev.filehelper_commands(self.db, {"afterSeq": cursor, "now": NOW})
        self.assertEqual([d["text"] for d in page["data"]], ["／帮助", "/帮助", "/待回"])
        self.assertEqual(page["excluded"], {"notSelf": 0, "nonText": 1, "gatewaySent": 1, "notCommand": 1})
        self.assertEqual(page["data"][0]["ageSeconds"], 90)
        again = ev.filehelper_commands(self.db, {"afterSeq": page["nextSeq"], "now": NOW})
        self.assertEqual(again["data"], [])
        small = ev.filehelper_commands(self.db, {"afterSeq": cursor, "limit": 1, "now": NOW})
        self.assertEqual([d["text"] for d in small["data"]], ["／帮助"])
        self.assertTrue(small["hasMore"])
        nxt = ev.filehelper_commands(self.db, {"afterSeq": small["nextSeq"], "now": NOW})
        self.assertEqual([d["text"] for d in nxt["data"]], ["/帮助", "/待回"])
        everything = ev.filehelper_commands(self.db, {"afterSeq": cursor, "all": "1", "now": NOW})
        self.assertIn("just a note", [d["text"] for d in everything["data"]])
        with self.assertRaises(ValueError):
            ev.filehelper_commands(self.db, {"afterSeq": "bogus"})

    def test_quote_reply_command_uses_typed_title_not_quoted_text(self):
        head = ev.filehelper_commands(self.db, {"now": NOW})["nextSeq"]
        quote = appmsg(57, "/发2", "<refermsg><type>1</type><svrid>9</svrid>"
                                   f"<chatusr>{ME}</chatusr><content>/发3 别的人</content></refermsg>")
        self.db.add(ev.FILEHELPER, ME, quote, ts=NOW - 30, local_type=(57 << 32) | 49)
        link = appmsg(5, "/发4 链接标题")
        self.db.add(ev.FILEHELPER, ME, link, ts=NOW - 20, local_type=(5 << 32) | 49)
        page = ev.filehelper_commands(self.db, {"afterSeq": head, "now": NOW})
        self.assertEqual([d["text"] for d in page["data"]], ["/发2"])
        self.assertTrue(page["data"][0]["quoteReply"])
        self.assertEqual(page["excluded"]["nonText"], 1)

    def test_mute_command_check(self):
        head = ev.filehelper_commands(self.db, {"now": NOW})["nextSeq"]
        self.archive([(ev.FILEHELPER, "/免打扰 测试群", NOW - 2000)])
        self.db.add(ev.FILEHELPER, ME, "/免打扰 测试群", ts=NOW - 1995, origin=1)  # gateway sent
        self.db.add(ev.FILEHELPER, ME, "/免打扰 测试群", ts=NOW - 60)
        self.db.add(ev.FILEHELPER, ME, "/取消免打扰 测试", ts=NOW - 50)
        self.db.add(ev.FILEHELPER, ME, "/免打扰 别的群", ts=NOW - 40)
        self.db.add(ev.FILEHELPER, ME, "/免打扰 测试群", ts=NOW - 700 - 86400)
        cmds = {d["text"] + str(d["time"]): d["seq"] for d in ev.filehelper_commands(
            self.db, {"afterSeq": "s:0", "now": NOW, "limit": 50})["data"]}
        good = cmds["/免打扰 测试群" + str(NOW - 60)]
        check = lambda seq, muted=True, chat=ROOM: ev.command_check(  # noqa: E731
            self.db, {"seq": seq, "chatId": chat, "muted": muted, "now": NOW})
        ok = check(good)
        self.assertTrue(ok["ok"], ok)
        self.assertEqual((ok["verb"], ok["nameMatch"]), ("/免打扰", "exact"))
        self.assertIn("different chat", check(good, chat=ALICE)["reason"])
        self.assertIn("does not ask", check(good, muted=False)["reason"])
        unmute = cmds["/取消免打扰 测试" + str(NOW - 50)]
        self.assertEqual(check(unmute, muted=False)["nameMatch"], "substring")
        self.assertIn("different chat", check(cmds["/免打扰 别的群" + str(NOW - 40)])["reason"])
        self.assertIn("old", check(cmds["/免打扰 测试群" + str(NOW - 700 - 86400)])["reason"])
        sent_seq = None
        conn = self.db.raw("message\\message_0.db")
        row = conn.execute(f'SELECT sort_seq, local_id FROM "{table(ev.FILEHELPER)}" WHERE create_time=?',
                           (NOW - 1995,)).fetchone()
        conn.close()
        sent_seq = ev.format_cursor(row[0], 0, row[1])
        self.assertIn("sent by the gateway", check(sent_seq)["reason"])
        self.assertIn("exact s:", check("acceptance-fabricated-0001")["reason"])
        self.assertIn("exact s:", check(str((NOW - 60) * 1000))["reason"])
        self.assertIn("no filehelper message", check(ev.format_cursor((NOW - 60) * 1000, 0, 999))["reason"])
        self.db.add(ev.FILEHELPER, ALICE, "/免打扰 测试群", ts=NOW - 30)
        alice = [d for d in ev.filehelper_commands(self.db, {"afterSeq": "s:0", "now": NOW, "all": 1,
                                                            "limit": 50})["data"]]
        self.assertFalse(any(d["time"] == NOW - 30 for d in alice))  # not self: not a command
        conn = self.db.raw("message\\message_0.db")
        row = conn.execute(f'SELECT sort_seq, local_id FROM "{table(ev.FILEHELPER)}" WHERE create_time=?',
                           (NOW - 30,)).fetchone()
        conn.close()
        self.assertIn("not typed by the owner", check(ev.format_cursor(row[0], 0, row[1]))["reason"])

    def test_events_flag_filehelper_commands(self):
        self.scan()
        self.archive([(ev.FILEHELPER, "/发2 推送引用", NOW - 10)])
        self.db.add(ev.FILEHELPER, ME, "/发2 推送引用", ts=NOW - 9, origin=1)
        self.db.add(ev.FILEHELPER, ME, "/待回 工作", ts=NOW - 5)
        self.scan()
        page = self.read(afterSeq=0, commandsOnly=1)
        self.assertEqual([e["text"] for e in page["data"]], ["/待回 工作"])
        sent = self.read(afterSeq=0)["data"][0]
        self.assertTrue(sent["gatewaySent"])
        self.assertFalse(sent["isCommand"])


class UnrepliedTests(Base):
    def test_extension_fields_and_extra_chats(self):
        # Alice: we talked 200 days ago, now a missed call then a closing word
        self.db.add(ALICE, ME, "see you", ts=NOW - 200 * 86400 - 8000, rel="message\\message_1.db")
        self.db.add(ALICE, ALICE, call_xml("Call canceled by caller"), ts=NOW - 7200, local_type=50)
        self.db.add(ALICE, ALICE, "好的", ts=NOW - 7100)
        # Bob: sent me a transfer, I answered with text but did not accept it
        self.db.add(BOB, BOB, transfer_xml(1, "T9", BOB, ME, NOW + 7200), ts=NOW - 9000,
                    local_type=ev.TRANSFER_LOCAL_TYPE)
        self.db.add(BOB, ME, "谢谢", ts=NOW - 8000)
        # group: @all after my last message
        self.db.add(ROOM, ME, "hi all", ts=NOW - 20000)
        self.db.add(ROOM, ALICE, "@所有人 今晚开会", ts=NOW - 10000,
                    source="<msgsource><atuserlist>notify@all</atuserlist></msgsource>")
        result = ev.unreplied_ext(self.db, {"minHours": 0, "maxDays": 14, "now": NOW})
        by_chat = {item["chatId"]: item for item in result["data"]}
        alice = by_chat[ALICE]
        self.assertEqual(alice["lastInKind"], "closing-phrase")
        self.assertTrue(alice["missedCall"])
        self.assertEqual(alice["pendingKinds"], ["call", "closing-phrase"])
        self.assertEqual(alice["silentDays"], 200)
        self.assertTrue(alice["lastInMsgId"].startswith(f"{ALICE}/0/"))
        bob = by_chat[BOB]
        self.assertEqual(bob["reason"], "pending_transfer")
        self.assertEqual(bob["pendingTransfer"]["expiresAt"], NOW + 7200)
        self.assertNotIn("88", json.dumps(bob, ensure_ascii=False))
        room = by_chat[ROOM]
        self.assertTrue(room["mentionsAll"])
        self.assertEqual(room["atAll"]["senderName"], "爱丽丝")
        self.assertEqual(room["myGroupNickname"], "小示")
        self.assertEqual(result["extension"]["pendingTransferChats"], 1)
        # GW5 run[] (fix 2026-10-28): every incoming message after my last one
        self.assertEqual([(r["kind"], r["type"]) for r in alice["run"]], [("call", 50), ("text", 1)])
        self.assertTrue(alice["run"][0]["call"]["missed"])
        self.assertEqual(alice["runScope"], "all-incoming")
        self.assertFalse(alice["runTruncated"])
        self.assertTrue(all("subType" in m for m in alice["lastMessages"]))
        self.assertEqual(bob["run"], [])  # the transfer came before my reply
        parsed = ev.parse_message(ev.TRANSFER_LOCAL_TYPE, transfer_xml(1, "T8", BOB, ME, NOW + 60),
                                  None, group=False, from_self=False, me=ME)
        item = ev._run_item({"local_id": 3, "sort_seq": 5, "create_time": 6}, "message\\message_0.db",
                            BOB, parsed)
        self.assertEqual((item["kind"], item["subType"], item["transfer"]["expiresAt"]),
                         ("transfer", 2000, NOW + 60))
        self.assertNotIn("88", json.dumps(item, ensure_ascii=False))
        self.assertEqual(room["run"][0]["mention"], "all")
        self.assertEqual(room["runScope"], "mentions")
        for key in ("missedCall", "silentDays", "quotesMe", "run", "pendingKinds", "lastInKind"):
            self.assertIn(key, room)
        self.assertFalse(room["mentionsMe"])
        # accepted transfer is no longer pending
        self.db.add(BOB, ME, transfer_xml(3, "T9", BOB, ME, NOW + 7200), ts=NOW - 7000,
                    local_type=ev.TRANSFER_LOCAL_TYPE)
        again = ev.unreplied_ext(self.db, {"minHours": 0, "now": NOW})
        self.assertNotIn(BOB, {item["chatId"] for item in again["data"]})


class EventFeedTests(Base):
    def test_long_poll_wakes_on_new_rows(self):
        calls = []

        def run_worker(operation, payload, timeout=0):
            calls.append(operation)
            return ev.scan(self.db, dict(payload, now=NOW))

        feed = ev.EventFeed(run_worker, config={"eventsPollSeconds": 0.05, "eventsMinGapSeconds": 0.1,
                                                "eventsIdleScanSeconds": 0.2}, home=self.home)
        feed.scan_once()  # baseline
        feed.start()
        try:
            box, waiting, woken = {}, threading.Event(), []
            condition_wait = feed._cond.wait

            def wait(timeout=None):  # long enough that only a wake-up ends it: True
                waiting.set()
                woken.append(condition_wait(300))
                return woken[-1]

            with mock.patch.object(feed._cond, "wait", wait):
                reader = threading.Thread(target=lambda: box.update(feed.read({"afterSeq": "0", "wait": "40"})))
                reader.start()
                self.assertTrue(waiting.wait(300))
                self.db.add(ALICE, ALICE, "ping", ts=NOW)
                feed.trigger()
                reader.join(400)
            self.assertFalse(reader.is_alive())
            self.assertEqual([e["text"] for e in box["data"]], ["ping"])
            self.assertEqual(set(woken), {True})  # the scan ended the wait, not the clock
            self.assertEqual(set(calls), {"agentx_events_scan"})
            # no new rows: the wait times out with an empty page and the same cursor
            started = time.monotonic()
            empty = feed.read({"afterSeq": str(box["nextSeq"]), "wait": "0.5"})
            self.assertEqual(empty["data"], [])
            self.assertGreaterEqual(time.monotonic() - started, 0.45)
            self.assertEqual(empty["nextSeq"], box["nextSeq"])
        finally:
            feed.stop()
        self.assertFalse(feed.status()["running"])

    def test_worker_failure_backs_off_and_is_reported(self):
        def broken(operation, payload, timeout=0):
            raise RuntimeError("worker busy")

        feed = ev.EventFeed(broken, home=self.home)
        self.assertIsNone(feed.scan_once())
        status = feed.status()
        self.assertEqual(status["failures"], 1)
        self.assertIn("worker busy", status["lastError"])
        page = feed.read({"wait": "0"})
        self.assertEqual(page["ledger"], "not-initialized")

    def test_min_gap_throttles_change_triggered_scans(self):
        feed = ev.EventFeed(lambda *a, **k: {"watch": []}, home=self.home,
                            config={"eventsMinGapSeconds": 60, "eventsIdleScanSeconds": 0})
        feed.scan_once()
        self.assertFalse(feed._due(("changed",)))
        feed.min_gap = 0
        self.assertTrue(feed._due(("changed",)))

    def test_busy_gateway_skips_scans(self):
        calls = []
        feed = ev.EventFeed(lambda *a, **k: calls.append(1) or {}, home=self.home,
                            config={"eventsPollSeconds": 0.02}, busy=lambda: True)
        feed.start()
        deadline = time.time() + 300
        while time.time() < deadline and not feed.status()["skippedBusy"]:
            feed.trigger()
            time.sleep(0.02)
        feed.stop()
        # never scanned -> scans once even while busy; then a fresh scan yields
        self.assertEqual(calls, [1])
        self.assertGreater(feed.status()["skippedBusy"], 0)
        self.assertIn("scanLagSeconds", feed.status())

    def test_lock_timeout_backoff_is_capped(self):
        def boom(*a, **k):
            raise RuntimeError("Timed out waiting for the gateway worker lock")
        feed = ev.EventFeed(boom, home=self.home, config={})
        for _ in range(8):
            feed.scan_once()
        self.assertLessEqual(feed._backoff_until - feed.clock(), 5.0 + 0.01)


if __name__ == "__main__":
    unittest.main()
