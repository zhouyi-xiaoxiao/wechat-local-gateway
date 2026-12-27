"""Tests for agentx_admin (GW1/2/9/11/12/13/19).

Pure logic plus one HTTP integration test against the real gateway Handler
(skipped when psutil is missing).  Run in a staging copy with
WECHAT_GATEWAY_HOME pointing at a temp directory; nothing here touches the
Weixin UI or the live profile.
"""

import collections
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlparse

ROOT = pathlib.Path(__file__).resolve().parent
APP = ROOT.parent
TARGET = APP / "agentx_admin.py"
if "WECHAT_GATEWAY_HOME" not in os.environ:
    os.environ["WECHAT_GATEWAY_HOME"] = tempfile.mkdtemp(prefix="agentx-admin-home-")
SPEC = importlib.util.spec_from_file_location("agentx_admin_under_test", TARGET)
ad = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ad)

OWNER = "wxid_owner0000001"
T0 = datetime(2026, 10, 27, 10, 0, tzinfo=timezone.utc).timestamp()  # 10:00 London (GMT)


def sha(text):
    return hashlib.sha256(ad.canonical_text(text).encode("utf-8")).hexdigest()


class Clock:
    def __init__(self, start=T0):
        self.t = float(start)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds
        return self.t


class FakeApp:
    """GatewayState surface used by AdminService, with Archive-like replay."""

    def __init__(self):
        self.config = {}
        self.phase = "connected"
        self.account = OWNER
        self.allow_legacy_ui_writes = True
        self.worker_lock = threading.Lock()
        self.send_in_progress = threading.Event()
        self.agentx_in_progress = threading.Event()
        self._keepalive_state = {"processCount": 1}
        self.sent = []
        self.ledger = {}
        self.dispatches = collections.Counter()
        self.send_status = "verified"
        self.seq = 1793100000000
        self.agentx_script = None
        self.agentx_calls = []
        self.worker_calls = []
        self.worker_result = {"wxid": OWNER, "dbLagSeconds": 0.0, "errors": [],
                              "newestMessageAgeSeconds": 12.0, "writeShard": "message/message_0.db"}

    def send_text(self, receiver, text, key, *, expected_sha256=None, respond_async=False):
        prior = self.ledger.get(key)
        if prior and prior["status"] != "failed_retryable":
            return {"replayed": True, **prior}
        status = self.send_status
        record = {"idempotency_key": key, "receiver": receiver, "body_sha256": sha(text),
                  "status": status, "result_code": 0}
        if status != "failed_retryable":
            self.dispatches[key] += 1
            self.sent.append((receiver, text, key))
        if status == "verified":
            self.seq += 1000
            record["detail"] = {"readback": {"sort_seq": self.seq, "local_id": 7}}
            record["verification"] = {"verified": True, "readback": {"sort_seq": self.seq, "local_id": 7}}
        elif status == "failed_retryable":
            record["detail"] = {"error": "backend", "bridge": {"dispatchAttempted": False}}
        self.ledger[key] = {k: v for k, v in record.items() if k != "verification"}
        return {"replayed": False, **record}

    def agentx_write(self, op, body, key):
        prior = self.ledger.get(key)
        if prior and prior["status"] != "failed_retryable":
            code = {"verified": 200, "indeterminate": 200, "conflict": 409}.get(prior["status"], 200)
            return code, {**prior["payload"], "status": prior["status"], "replayed": True}
        self.agentx_calls.append((op, dict(body), key))
        if self.agentx_script:
            code, payload = self.agentx_script(op, body, key)
        else:
            payload = {"verified": True, "changed": True, "status": "verified"}
            if op == "remark":
                payload.update(before={"remark": "old", "description": ""},
                               after={"remark": body["remark"], "description": ""})
            else:
                payload.update(before=not body["pinned"], after=body["pinned"])
            code = 200
        if payload.get("dispatchAttempted") is not False:
            self.dispatches[key] += 1
        self.ledger[key] = {"status": payload.get("status"), "payload": payload}
        return code, {**payload, "replayed": False}

    def agentx_op_status(self, key):
        if key not in self.ledger:
            raise KeyError("Unknown pin/remark idempotency key")
        return {"idempotencyKey": key, "status": self.ledger[key]["status"], "operation": "remark"}

    def outbound_status(self, key):
        if key not in self.ledger:
            raise KeyError("Unknown idempotency key")
        return dict(self.ledger[key])

    def _worker(self, operation, payload, timeout=90):
        self.worker_calls.append((operation, payload, timeout))
        if operation == "agentx_admin_probe":
            return dict(self.worker_result)
        return {"found": True, "seq": 5, "operation": operation}


class Base(unittest.TestCase):
    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp(prefix="agentx-admin-"))
        self.clock = Clock()
        self.app = FakeApp()
        self.svc = self.make()

    def tearDown(self):
        self.svc.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    def make(self, **settings):
        config = {"agentxAdmin": settings} if settings else {}
        return ad.AdminService(self.app, home=self.home, config=config, clock=self.clock)

    def audit_text(self):
        path = self.home / "state" / "agentx-audit.jsonl"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def remark_write(self, key, username="wxid_aaa", remark="新备注", *, complete=True, code=200,
                     result=None, svc=None):
        svc = svc or self.svc
        body = {"username": username, "remark": remark}
        blocked = svc.gate_http("/v1/contacts/remark", body, key, "full")
        if blocked is None and complete:
            result = result or {"verified": True, "changed": True, "status": "verified",
                                "before": {"remark": "旧备注", "description": ""},
                                "after": {"remark": remark, "description": ""}}
            svc.complete_http("/v1/contacts/remark", body, key, code, result, "full")
        return blocked

    def send(self, key, receiver, text="你好", *, status="verified", extra=None):
        body = {"receiver": receiver, "text": text, **(extra or {})}
        blocked = self.svc.gate_http("/v1/messages/text", body, key, "full")
        if blocked is None:
            self.app.send_status = status
            result = self.app.send_text(receiver, text, key)
            result.update(ad.send_result_fields(result))
            code = 503 if result["status"] == "failed_retryable" else 200
            self.svc.complete_http("/v1/messages/text", body, key, code, result, "full")
        return blocked


class TimeTests(unittest.TestCase):
    def test_uk_dst_transitions(self):
        utc = lambda *a: datetime(*a, tzinfo=timezone.utc).timestamp()
        self.assertEqual(ad.london_offset_seconds(utc(2026, 10, 25, 0, 59, 59)), 3600)
        self.assertEqual(ad.london_offset_seconds(utc(2026, 10, 25, 1, 0, 0)), 0)
        self.assertEqual(ad.london_offset_seconds(utc(2026, 3, 29, 0, 59, 59)), 0)
        self.assertEqual(ad.london_offset_seconds(utc(2026, 3, 29, 1, 0, 0)), 3600)
        self.assertEqual(ad.london_day(utc(2026, 6, 30, 23, 30)), "2026-07-01")
        self.assertEqual(ad.london_day(utc(2026, 12, 31, 23, 30)), "2026-12-31")
        self.assertAlmostEqual(ad.seconds_until_london_midnight(utc(2026, 6, 30, 22, 0)), 3600, delta=1)
        self.assertAlmostEqual(ad.seconds_until_london_midnight(utc(2026, 12, 31, 22, 0)), 7200, delta=1)

    def test_matches_zoneinfo_when_available(self):
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo("Europe/London")
        except Exception:
            self.skipTest("no tzdata on this host")
        start = datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp()
        for step in range(0, 4 * 366 * 24, 7):
            ts = start + step * 3600
            expected = datetime.fromtimestamp(ts, zone).utcoffset().total_seconds()
            self.assertEqual(ad.london_offset_seconds(ts), expected, ts)

    def test_parse_since(self):
        self.assertEqual(ad.parse_since("1793100000"), 1793100000)
        self.assertEqual(ad.parse_since("1793100000000"), 1793100000)
        self.assertEqual(ad.parse_since("2026-10-27T10:00:00Z"), T0)
        with self.assertRaises(ValueError):
            ad.parse_since("yesterday")


class KillSwitchTests(Base):
    def test_pause_blocks_the_very_next_write(self):
        # a write just before the pause: a cached "not paused" would show below
        self.assertIsNone(self.remark_write("key-before-pause-01"))
        status, payload, _ = self.svc.handle("POST", "/v1/admin/writes", {},
                                             {"paused": True, "reason": "/暂停写"}, "full")
        self.assertEqual(status, 200)
        self.assertTrue(payload["paused"])
        flag = json.loads((self.home / "state" / "WRITES_PAUSED").read_text(encoding="utf-8"))
        self.assertEqual(flag["reason"], "/暂停写")
        checks = [
            ("/v1/contacts/remark", {"username": "wxid_a", "remark": "x"}),
            ("/v1/sessions/pin", {"chatId": "wxid_a", "pinned": True}),
            ("/v1/messages/text", {"receiver": "wxid_a", "text": "hi"}),
            ("/v1/groups", {"members": []}),
            ("/v1/contacts/labels", {"username": "wxid_a"}),
        ]
        for index, (path, body) in enumerate(checks):
            blocked = self.svc.gate_http(path, body, f"key-paused-0000{index}", "full")
            self.assertEqual(blocked[0], 423, path)
            self.assertEqual(blocked[1]["blockedBy"], "writesPaused")
        # Alerts/receipts to the owner's filehelper still go out.
        self.assertIsNone(self.svc.gate_http("/v1/messages/text",
                                             {"receiver": "filehelper", "text": "✅"},
                                             "key-filehelper-001", "full"))
        self.svc.handle("POST", "/v1/admin/writes", {}, {"paused": False}, "full")
        self.assertFalse((self.home / "state" / "WRITES_PAUSED").exists())
        self.clock.advance(8)  # contact writes stay 8 s apart
        self.assertIsNone(self.remark_write("key-after-resume-01"))

    def test_only_full_key_can_toggle(self):
        status, payload, _ = self.svc.handle("POST", "/v1/admin/writes", {}, {"paused": True}, "read")
        self.assertEqual(status, 403)
        self.assertEqual(self.svc.handle("POST", "/v1/admin/writes", {}, {"paused": True}, None)[0], 401)
        self.assertEqual(self.svc.handle("POST", "/v1/admin/writes", {}, {"paused": "yes"}, "full")[0], 400)
        self.assertEqual(self.svc.handle("GET", "/v1/admin/writes", {}, None, "read")[0], 200)

    def test_manual_flag_file_pauses(self):
        (self.home / "state" / "WRITES_PAUSED").write_text("", encoding="utf-8")
        blocked = self.remark_write("key-manual-flag-01")
        self.assertEqual(blocked[0], 423)
        self.assertEqual(blocked[1]["reason"], "flag file present")
        self.assertEqual(ad.writes_block_reason(self.home, "remark", "wxid_a"),
                         "writes paused: flag file present")
        self.assertIsNone(ad.writes_block_reason(self.home, "send", "filehelper"))

    def test_owner_mismatch_freezes_everything(self):
        self.svc.stop()
        self.svc = self.make(ownerWxid=OWNER)
        self.app.account = "wxid_someoneelse"
        blocked = self.svc.gate_http("/v1/messages/text", {"receiver": "filehelper", "text": "x"},
                                     "key-owner-mismatch-1", "full")
        self.assertEqual(blocked[0], 423)
        self.assertFalse(blocked[1]["ownAccountMatch"])
        health = self.svc.health()
        self.assertFalse(health["ownAccountMatch"])
        self.assertFalse(health["writerReady"])
        self.assertIn("ownAccountMismatch", health["writerBlockedBy"])

    def test_unknown_owner_freezes_writes_including_filehelper(self):
        self.app.account = None
        blocked = self.svc.gate_http("/v1/messages/text", {"receiver": "filehelper", "text": "x"},
                                     "key-owner-unknown-01", "full")
        self.assertEqual(blocked[0], 423)
        self.assertEqual(blocked[1]["blockedBy"], "ownerUnknown")
        self.assertIsNone(blocked[1]["ownAccountMatch"])

    def test_stale_login_probe_means_unknown_owner_and_not_ok(self):
        self.app.last_probe_at = self.clock() - 30
        self.assertIsNone(self.remark_write("key-probe-fresh-001", complete=False))
        self.assertFalse(self.svc.health()["stale"])
        self.app.last_probe_at = self.clock() - 61
        blocked = self.remark_write("key-probe-stale-001", complete=False)
        self.assertEqual((blocked[0], blocked[1]["blockedBy"]), (423, "ownerUnknown"))
        health = self.svc.health()
        self.assertFalse(health["ok"])
        self.assertTrue(health["stale"])
        self.assertIn("probeStale", health["notOkReasons"])
        self.assertEqual(health["probe"]["staleAfterSeconds"], 60.0)
        self.app.last_probe_at = None
        self.assertTrue(self.svc.health()["stale"])

    def test_command_claims_are_single_use(self):
        ok, _ = self.svc.claim_command("s:1:0:5", "key-mute-claim-a01", "1@chatroom")
        self.assertTrue(ok)
        self.assertTrue(self.svc.claim_command("s:1:0:5", "key-mute-claim-a01", "1@chatroom")[0])
        ok, reason = self.svc.claim_command("s:1:0:5", "key-mute-claim-b01", "1@chatroom")
        self.assertFalse(ok)
        self.assertIn("already", reason)
        self.svc.finish_command("s:1:0:5", "key-mute-claim-a01", used=False)  # released
        self.assertTrue(self.svc.claim_command("s:1:0:5", "key-mute-claim-b01", "1@chatroom")[0])
        self.svc.finish_command("s:1:0:5", "key-mute-claim-b01", used=True)
        self.assertFalse(self.svc.claim_command("s:1:0:5", "key-mute-claim-c01", "1@chatroom")[0])


class SendQuotaTests(Base):
    def test_twenty_per_london_day_excluding_filehelper(self):
        for n in range(20):
            self.assertIsNone(self.send(f"key-send-quota-{n:04d}", f"wxid_p{n}"))
        blocked = self.send("key-send-quota-0020", "wxid_p20")
        self.assertEqual(blocked[0], 429)
        self.assertIn("Retry-After", blocked[2])
        self.assertIn("quota", blocked[1]["error"])
        for n in range(25):
            self.assertIsNone(self.send(f"key-filehelper-{n:04d}", "filehelper"))
        # Same key again is a replay, not a new send.
        self.assertIsNone(self.send("key-send-quota-0003", "wxid_p3"))
        self.assertEqual(self.app.dispatches["key-send-quota-0003"], 1)
        self.assertEqual(self.svc.quota_state()["send"]["used"], 20)
        # The next London day starts a fresh budget (10:00 -> 00:00:30 next day).
        self.clock.advance(14 * 3600 + 30)
        self.assertIsNone(self.send("key-send-nextday-01", "wxid_p20"))

    def test_failed_retryable_releases_the_slot(self):
        for n in range(19):
            self.send(f"key-send-fill-{n:04d}", f"wxid_f{n}")
        self.assertIsNone(self.send("key-send-retry-001", "wxid_r", status="failed_retryable"))
        self.assertEqual(self.svc.quota_state()["send"]["used"], 19)
        self.assertIsNone(self.send("key-send-other-001", "wxid_o"))
        self.assertEqual(self.send("key-send-other-002", "wxid_o2")[0], 429)

    def test_group_send_requires_confirmation(self):
        blocked = self.send("key-group-noconf-01", "123456@chatroom")
        self.assertEqual(blocked[0], 400)
        self.assertIn("confirmation", blocked[1]["error"])
        self.assertIsNone(self.send("key-group-conf-001", "123456@chatroom",
                                    extra={"confirmation": "user-confirmed:37"}))

    def test_send_result_fields_seq(self):
        result = self.app.send_text("wxid_x", "hello", "key-seq-0000000001")
        fields = ad.send_result_fields(result)
        self.assertTrue(fields["verified"])
        self.assertEqual(fields["seq"], self.app.seq)
        replay = self.app.send_text("wxid_x", "hello", "key-seq-0000000001")
        self.assertEqual(ad.send_result_fields(replay)["seq"], self.app.seq)
        self.assertIsNone(ad.send_result_fields({"status": "indeterminate"})["seq"])


class ContactLimiterTests(Base):
    def test_eight_seconds_apart_measured_from_completion(self):
        self.assertIsNone(self.remark_write("key-contact-a-0001", complete=False))
        blocked = self.remark_write("key-contact-b-0001")
        self.assertEqual(blocked[0], 429)
        self.assertIn("in progress", blocked[1]["error"])
        self.clock.advance(6)
        self.svc.complete_http("/v1/contacts/remark", {"username": "wxid_aaa", "remark": "x"},
                               "key-contact-a-0001", 200,
                               {"verified": True, "changed": True, "status": "verified"}, "full")
        self.clock.advance(7.5)
        blocked = self.remark_write("key-contact-b-0001")
        self.assertEqual(blocked[0], 429)
        self.assertLessEqual(blocked[1]["retryAfterSeconds"], 0.6)
        self.clock.advance(0.6)
        self.assertIsNone(self.remark_write("key-contact-b-0001"))

    def test_no_ui_outcomes_are_refunded(self):
        self.assertIsNone(self.remark_write(
            "key-contact-noop-01", result={"verified": True, "changed": False, "status": "verified",
                                           "precheck": "already-in-state",
                                           "dispatchAttempted": False}))
        self.assertIsNone(self.remark_write(
            "key-contact-conf-01", code=409, result={"conflict": True, "status": "conflict",
                                                     "dispatchAttempted": False}))
        self.assertEqual(self.svc.quota_state()["contact"]["used"], 0)
        self.assertIsNone(self.remark_write("key-contact-real-01"))
        self.assertEqual(self.svc.quota_state()["contact"]["used"], 1)

    def test_two_hundred_per_day(self):
        for n in range(200):
            self.assertIsNone(self.remark_write(f"key-contact-day-{n:04d}"), n)
            self.clock.advance(8.1)
        blocked = self.remark_write("key-contact-day-0200")
        self.assertEqual(blocked[0], 429)
        self.assertIn("daily", blocked[1]["error"])
        pin = self.svc.gate_http("/v1/sessions/pin", {"chatId": "wxid_z", "pinned": True},
                                 "key-pin-after-limit", "full")
        self.assertIsNone(pin)  # D25: pins have their own budget (fix 2026-10-28)

    def pin_write(self, key, chat="wxid_z", kind="pin"):
        path, body = (("/v1/sessions/pin", {"chatId": chat, "pinned": True}) if kind == "pin" else
                      ("/v1/sessions/mute", {"chatId": chat, "muted": True,
                                             "userCommandSeq": "s:1:0:1"}))
        blocked = self.svc.gate_http(path, body, key, "full")
        if blocked is None:
            self.svc.complete_http(path, body, key, 200, {"verified": True, "changed": True,
                                                          "dispatchAttempted": True,
                                                          "before": False, "after": True}, "full")
        return blocked

    def test_pins_have_own_120_budget_and_leave_contact_budget_alone(self):
        for n in range(120):
            self.assertIsNone(self.pin_write(f"key-pin-day-{n:04d}", kind="mute" if n == 7 else "pin"), n)
        blocked = self.pin_write("key-pin-day-0120")
        self.assertEqual(blocked[0], 429)
        self.assertIn("pin/mute limit", blocked[1]["error"])
        quota = self.svc.quota_state()
        self.assertEqual((quota["pin"]["used"], quota["pin"]["limit"]), (120, 120))
        self.assertEqual(quota["contact"]["used"], 0)
        self.assertNotIn("pin", quota["contact"]["kinds"])
        for n in range(200):  # all 200 contact writes still available
            self.assertIsNone(self.remark_write(f"key-contact-after-pins-{n:04d}"), n)
            self.clock.advance(8.1)
        self.assertEqual(self.remark_write("key-contact-after-pins-0200")[0], 429)

    def test_pin_kinds_never_join_contact_budget_even_if_configured(self):
        svc = self.make(contactWriteKinds=["remark", "pin", "mute"])
        self.addCleanup(svc.stop)
        self.assertEqual(svc.settings["contactWriteKinds"], ("remark",))

    def test_old_pin_reservations_move_to_pin_class(self):
        with self.svc.store.tx(immediate=True) as db:
            db.execute("INSERT INTO reservations(key,class,day,kind,target_hash,status,created_ts) "
                       "VALUES('key-old-pin-000001','contact',?,'pin','x','consumed',?)",
                       (ad.london_day(self.clock()), self.clock()))
        svc = self.make()
        self.addCleanup(svc.stop)
        quota = svc.quota_state()
        self.assertEqual((quota["contact"]["used"], quota["pin"]["used"]), (0, 1))

    def test_kinds_are_configurable(self):
        self.svc = self.make(contactWriteKinds=["remark"])
        self.assertIsNone(self.remark_write("key-contact-cfg-001", complete=False))
        self.assertIsNone(self.svc.gate_http("/v1/contacts/labels", {"username": "wxid_z", "add": ["x"]},
                                             "key-labels-not-limited", "full"))


class AuditAndOpsTests(Base):
    def test_audit_has_no_text_and_is_chained(self):
        self.send("key-audit-send-001", "wxid_b", text="秘密内容 4930")
        self.remark_write("key-audit-remark-01", remark="张三 ABC 课程群B")
        self.svc.handle("POST", "/v1/admin/writes", {}, {"paused": True, "reason": "test"}, "full")
        self.remark_write("key-audit-blocked-1")
        text = self.audit_text()
        self.assertNotIn("秘密内容", text)
        self.assertNotIn("张三", text)
        self.assertNotIn("旧备注", text)
        self.assertIn(sha("秘密内容 4930"), text)
        self.assertIn("write_blocked", text)
        path = self.home / "state" / "agentx-audit.jsonl"
        self.assertTrue(ad.verify_audit_chain(path)["ok"])
        lines = path.read_text(encoding="utf-8").splitlines()
        seqs = [json.loads(line)["seq"] for line in lines]
        self.assertEqual(seqs, list(range(1, len(lines) + 1)))
        reopened = ad.AuditLog(path)
        self.assertEqual(reopened.append("probe")["seq"], len(lines) + 1)
        self.assertTrue(ad.verify_audit_chain(path)["ok"])
        lines[1] = lines[1].replace('"verified":true', '"verified":false')
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertFalse(ad.verify_audit_chain(path)["ok"])

    def test_ops_by_batch_since_and_key(self):
        for n, user in enumerate(("wxid_u1", "wxid_u2")):
            body = {"username": user, "remark": f"R{n}", "batch": "W1-03"}
            self.assertIsNone(self.svc.gate_http("/v1/contacts/remark", body, f"key-ops-batch-{n:03d}", "full"))
            self.svc.complete_http("/v1/contacts/remark", body, f"key-ops-batch-{n:03d}", 200,
                                   {"verified": True, "changed": True, "status": "verified",
                                    "before": {"remark": f"old{n}", "description": ""},
                                    "after": {"remark": f"R{n}", "description": ""}}, "full")
            self.clock.advance(9)
        page = self.svc.handle("GET", "/v1/ops", {"batch": "W1-03"}, None, "read")[1]
        self.assertEqual(page["count"], 2)
        self.assertEqual(page["data"][0]["before"], {"remark": "old0", "description": ""})
        self.assertEqual(page["data"][1]["after"]["remark"], "R1")
        self.assertEqual(page["summary"], {"verified": 2})
        since = self.svc.ops(since=str(int(T0 + 5)))
        self.assertEqual([item["target"] for item in since["data"]], ["wxid_u2"])
        self.send("key-ops-send-00001", "wxid_s", text="hello")
        op = self.svc.handle("GET", "/v1/ops", {"key": "key-ops-send-00001"}, None, "read")[1]
        self.assertEqual(op["kind"], "send")
        self.assertEqual(op["after"]["seq"], self.app.seq)
        self.assertEqual(op["after"]["textSha256"], sha("hello"))
        # Keys written before this module existed come from the archive.
        self.app.ledger["key-legacy-remark-01"] = {"status": "verified", "payload": {}}
        legacy = self.svc.ops(key="key-legacy-remark-01")
        self.assertEqual(legacy["ledger"], "archive")
        self.assertEqual(self.svc.handle("GET", "/v1/ops", {}, None, "read")[0], 400)
        self.assertEqual(self.svc.handle("GET", "/v1/ops", {"key": "key-missing-000001"}, None, "read")[0], 404)


class JobQueueTests(Base):
    def submit(self, jobs, batch=None):
        status, payload, _ = self.svc.handle("POST", "/v1/jobs", {}, {"jobs": jobs, "batch": batch}, "full")
        self.assertIn(status, (202, 409), payload)
        return payload

    def run_all(self, limit=50, step=8.5):
        order = []
        for _ in range(limit):
            before = {row["id"]: row["status"] for row in self.svc.jobs(limit=500)["data"]}
            self.svc.run_pending_once()
            after = {row["id"]: row for row in self.svc.jobs(limit=500)["data"]}
            for job_id, row in after.items():
                if before.get(job_id) != row["status"] and row["status"] not in ("queued", "running"):
                    order.append((row["kind"], row["status"], job_id))
            if not any(r["status"] == "queued" for r in after.values()):
                break
            self.clock.advance(step)
        return order

    def test_lane_priority_and_sends_jump_the_queue(self):
        self.submit([{"kind": "remark", "username": f"wxid_r{n}", "remark": f"R{n}"} for n in range(3)],
                    batch="W0")
        self.submit([{"kind": "pin", "chatId": "wxid_p", "pinned": True}])
        self.submit([{"kind": "send", "receiver": "wxid_s", "text": "先发这条"}])
        self.svc.run_pending_once()
        self.svc.run_pending_once()
        kinds = [op for op, _, _ in self.app.agentx_calls]
        self.assertEqual(self.app.sent[0][0], "wxid_s")
        self.assertEqual(kinds, ["pin"])
        # Remarks wait for the 8 s gap; a send arriving meanwhile goes first.
        self.clock.advance(9)
        self.svc.run_pending_once()
        self.assertEqual([op for op, _, _ in self.app.agentx_calls], ["pin", "remark"])
        self.submit([{"kind": "send", "receiver": "wxid_s2", "text": "插队"}])
        wait = self.svc.run_pending_once()
        self.assertEqual(self.app.sent[-1][0], "wxid_s2")
        self.assertLess(wait, 1)
        wait = self.svc.run_pending_once()
        self.assertGreater(wait, 7)  # next remark must wait for the limiter
        self.assertEqual(len(self.app.agentx_calls), 2)
        order = self.run_all()
        self.assertEqual([kind for kind, _, _ in order], ["remark", "remark"])
        lanes = self.svc.lane_lengths()
        self.assertEqual(sum(v["queued"] for v in lanes.values()), 0)

    def test_pause_resume_cancel(self):
        jobs = self.submit([{"kind": "remark", "username": f"wxid_c{n}", "remark": "x"} for n in range(4)],
                           batch="W1-01")["jobs"]
        self.svc.handle("POST", "/v1/jobs/control", {}, {"action": "pause", "scope": "lane",
                                                          "lane": "contact"}, "full")
        self.svc.run_pending_once()
        self.assertEqual(self.app.agentx_calls, [])
        self.svc.handle("POST", "/v1/jobs/control", {}, {"action": "resume", "lane": "contact"}, "full")
        self.svc.run_pending_once()
        self.assertEqual(len(self.app.agentx_calls), 1)
        status, result, _ = self.svc.handle("POST", "/v1/jobs/control", {},
                                            {"action": "cancel", "batch": "W1-01"}, "full")
        self.assertEqual(result["affected"], 3)
        self.clock.advance(20)
        self.svc.run_pending_once()
        self.assertEqual(len(self.app.agentx_calls), 1)
        statuses = [row["status"] for row in self.svc.jobs(batch="W1-01")["data"]]
        self.assertEqual(statuses, ["done", "cancelled", "cancelled", "cancelled"])
        self.svc.handle("POST", "/v1/jobs/control", {}, {"action": "pause"}, "full")
        self.submit([{"kind": "send", "receiver": "wxid_q", "text": "x"}])
        self.svc.run_pending_once()
        self.assertEqual(self.app.sent, [])
        self.assertTrue(self.svc.health()["queue"]["paused"])
        self.svc.handle("POST", "/v1/jobs/control", {}, {"action": "resume"}, "full")
        self.svc.run_pending_once()
        self.assertEqual(len(self.app.sent), 1)
        self.assertEqual(jobs[0]["lane"], "contact")

    def test_runner_yields_to_direct_send(self):
        self.submit([{"kind": "pin", "chatId": "wxid_y", "pinned": True}])
        self.app.send_in_progress.set()
        self.assertEqual(self.svc.run_pending_once(), 1.0)
        self.assertEqual(self.app.agentx_calls, [])
        self.app.send_in_progress.clear()
        self.svc.run_pending_once()
        self.assertEqual(len(self.app.agentx_calls), 1)

    def test_restart_resumes_without_duplicates(self):
        self.submit([{"kind": "remark", "username": "wxid_rs", "remark": "R"},
                     {"kind": "send", "receiver": "wxid_rs", "text": "hi"}])
        rows = self.svc.jobs()["data"]
        # Simulate a crash after both dispatched but before the queue recorded it.
        self.app.agentx_write("remark", {"username": "wxid_rs", "remark": "R"}, rows[0]["execKey"])
        self.app.send_text("wxid_rs", "hi", rows[1]["execKey"])
        with self.svc.store.tx(immediate=True) as db:
            db.execute("UPDATE jobs SET status='running', attempts=1")
        self.svc.stop()
        restarted = ad.AdminService(self.app, home=self.home, config={}, clock=self.clock)
        self.svc = restarted
        notes = [row["note"] for row in restarted.jobs()["data"]]
        self.assertEqual(notes, ["resumed-after-restart"] * 2)
        for _ in range(4):
            restarted.run_pending_once()
            self.clock.advance(9)
        final = {row["kind"]: row["status"] for row in restarted.jobs()["data"]}
        self.assertEqual(final, {"remark": "done", "send": "done"})
        self.assertEqual(self.app.dispatches[rows[0]["execKey"]], 1)
        self.assertEqual(self.app.dispatches[rows[1]["execKey"]], 1)
        self.assertEqual(len(self.app.sent), 1)

    def test_three_consecutive_failures_stop_everything(self):
        def indeterminate(op, body, key):
            return 200, {"verified": False, "status": "indeterminate", "dispatchAttempted": True,
                         "error": "readback mismatch"}
        self.app.agentx_script = indeterminate
        self.submit([{"kind": "remark", "username": f"wxid_f{n}", "remark": "x"} for n in range(5)],
                    batch="W1-02")
        self.run_all(limit=30, step=9)
        rows = self.svc.jobs(batch="W1-02")["data"]
        self.assertEqual([r["status"] for r in rows], ["unknown"] * 3 + ["queued"] * 2)
        # Each job got exactly one retry under a new key (content-idempotent kinds).
        keys = [key for _, _, key in self.app.agentx_calls]
        self.assertEqual(len(keys), 6)
        self.assertTrue(keys[1].endswith(":r2"))
        health = self.svc.health()
        self.assertTrue(health["writesPaused"])
        self.assertTrue(health["queue"]["autoStopped"])
        self.assertTrue(health["writes"]["auto"])
        alert = [text for receiver, text, _ in self.app.sent if receiver == "filehelper"]
        self.assertEqual(len(alert), 1)
        self.assertTrue(alert[0].startswith("⚠️"))
        self.assertIn("/继续写", alert[0])
        self.clock.advance(60)
        self.svc.run_pending_once()
        self.assertEqual(len(self.app.agentx_calls), 6)
        self.app.agentx_script = None
        self.svc.set_writes_paused(False, "/继续写")
        self.assertFalse(self.svc.queue_state()["paused"])
        self.assertEqual(self.svc.queue_state()["consecutiveFailures"], 0)
        self.run_all(limit=10, step=9)
        self.assertEqual([r["status"] for r in self.svc.jobs(batch="W1-02")["data"]][-2:], ["done", "done"])

    def test_conflict_after_retry_counts_as_done(self):
        calls = {"n": 0}

        def script(op, body, key):
            calls["n"] += 1
            if calls["n"] == 1:
                return 200, {"verified": False, "status": "indeterminate", "dispatchAttempted": True}
            return 409, {"conflict": True, "status": "conflict", "dispatchAttempted": False,
                         "before": {"remark": "新", "description": ""}}
        self.app.agentx_script = script
        self.submit([{"kind": "remark", "username": "wxid_cf", "remark": "新", "expectedRemark": "旧"}])
        self.run_all(limit=5, step=9)
        row = self.svc.jobs()["data"][0]
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["result"]["note"], "already applied by an earlier attempt")
        self.assertNotIn("remark", row["payload"])

    def test_submit_validation_and_idempotency(self):
        status, payload, _ = self.svc.handle("POST", "/v1/jobs", {}, {"kind": "mute", "chatId": "wxid_m"}, "full")
        self.assertEqual(status, 400)
        self.assertIn("explicit user command", payload["error"])
        status, payload, _ = self.svc.handle("POST", "/v1/jobs", {},
                                             {"kind": "send", "receiver": "1@chatroom", "text": "x"}, "full")
        self.assertEqual(status, 400)
        self.assertEqual(self.svc.handle("POST", "/v1/jobs", {}, {"kind": "labels", "username": "wxid_l"},
                                         "full")[0], 400)  # not wired yet
        self.assertEqual(self.svc.handle("POST", "/v1/jobs", {}, {"kind": "pin", "chatId": "x"}, "read")[0], 403)
        headers = {"Idempotency-Key": "job-key-header-0001"}
        first = self.svc.handle("POST", "/v1/jobs", {}, {"kind": "pin", "chatId": "wxid_i", "pinned": True},
                                "full", headers)
        again = self.svc.handle("POST", "/v1/jobs", {}, {"kind": "pin", "chatId": "wxid_i", "pinned": True},
                                "full", headers)
        self.assertEqual(first[1]["jobs"][0]["idempotencyKey"], "job-key-header-0001")
        self.assertTrue(first[1]["jobs"][0]["created"])
        self.assertFalse(again[1]["jobs"][0]["created"])
        clash = self.svc.handle("POST", "/v1/jobs", {}, {"kind": "pin", "chatId": "wxid_i", "pinned": False},
                                "full", headers)
        self.assertEqual(clash[0], 409)

    def test_send_text_scrubbed_and_quota_rejects(self):
        for n in range(20):
            self.send(f"key-fill-quota-{n:04d}", f"wxid_q{n}")
        self.submit([{"kind": "send", "receiver": "wxid_late", "text": "第二十一条"},
                     {"kind": "send", "receiver": "filehelper", "text": "回执"}])
        self.run_all(limit=4)
        rows = {row["target"]: row for row in self.svc.jobs()["data"]}
        self.assertEqual(rows["wxid_late"]["status"], "rejected")
        self.assertEqual(rows["filehelper"]["status"], "done")
        with self.svc.store.tx() as db:
            stored = [r[0] for r in db.execute("SELECT payload_json FROM jobs")]
        self.assertFalse(any("第二十一条" in s or "回执" in s for s in stored))
        self.assertEqual(rows["filehelper"]["payload"]["textSha256"], sha("回执"))


    def test_empty_owner_holds_job_after_account_switch(self):
        self.submit([{"kind": "send", "receiver": "wxid_s", "text": "queued on A"}])
        self.app.account = "wxid_other_account"
        self.svc.run_pending_once()
        self.assertEqual(self.app.sent, [])
        row = self.svc.jobs(limit=10)["data"][0]
        self.assertEqual(row["status"], "queued")
        self.assertIn("differs", row["note"] or "")
        self.app.account = OWNER
        self.svc.run_pending_once()
        self.assertEqual(self.app.sent[0][0], "wxid_s")

    def test_empty_owner_holds_job_queued_before_account_was_recorded(self):
        self.submit([{"kind": "send", "receiver": "wxid_s", "text": "legacy"}])
        with self.svc.store.tx(immediate=True) as db:
            db.execute("UPDATE jobs SET account_wxid=NULL")
        self.svc.run_pending_once()
        self.assertEqual(self.app.sent, [])
        row = self.svc.jobs(limit=10)["data"][0]
        self.assertEqual(row["status"], "queued")
        self.assertIn("before the account was recorded", row["note"] or "")


class WatchdogTests(Base):
    def at(self, hour, minute=0, day=27):
        self.clock.t = datetime(2026, 10, day, hour, minute, tzinfo=timezone.utc).timestamp()
        return self.clock.t

    def alerts(self):
        return [text for receiver, text, _ in self.app.sent if receiver == "filehelper"]

    def test_not_armed_until_first_heartbeat(self):
        self.at(12)
        self.assertEqual(self.svc.watchdog_tick(), [])

    def test_alert_repeat_cap_and_recovery(self):
        self.at(10, 0)
        self.svc.handle("POST", "/v1/agent/heartbeat", {}, {"agent": "mac", "host": "laptop"}, "read")
        self.at(10, 15)
        self.assertEqual(self.svc.watchdog_tick(), [])
        self.at(10, 21)
        sent = self.svc.watchdog_tick()
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("⚠️微信助理：Mac 端 21 分钟没有心跳（最后 10:00）"))
        self.at(10, 30)
        self.assertEqual(self.svc.watchdog_tick(), [])
        self.at(16, 20)
        self.assertEqual(self.svc.watchdog_tick(), [])
        self.at(16, 22)
        self.assertEqual(len(self.svc.watchdog_tick()), 1)
        self.at(22, 23)
        self.assertEqual(len(self.svc.watchdog_tick()), 1)
        self.at(9, 0, day=28)
        self.assertEqual(self.svc.watchdog_tick(), [])  # capped at 3 per incident
        self.assertEqual(len(self.alerts()), 3)
        self.at(9, 5, day=28)
        reply = self.svc.heartbeat({"agent": "mac"})
        self.assertTrue(reply["recovered"])
        self.svc.watchdog_tick()
        self.assertEqual(len(self.alerts()), 4)
        self.assertTrue(self.alerts()[-1].startswith("✅微信助理：Mac 端已恢复（09:05）"))
        self.assertTrue(all(not text.startswith(("/", "／")) for text in self.alerts()))
        self.svc.watchdog_tick()
        self.assertEqual(len(self.alerts()), 4)

    def test_quiet_hours(self):
        self.at(22, 50)
        self.svc.heartbeat({"agent": "mac"})
        self.at(23, 30)
        self.assertEqual(self.svc.watchdog_tick(), [])
        self.at(7, 59, day=28)
        self.assertEqual(self.svc.watchdog_tick(), [])
        self.at(8, 0, day=28)
        self.assertEqual(len(self.svc.watchdog_tick()), 1)

    def test_recovery_outside_window_waits_for_morning(self):
        self.at(21, 0)
        self.svc.heartbeat({"agent": "laptop"})
        self.at(21, 25)
        self.assertEqual(len(self.svc.watchdog_tick()), 1)
        self.assertIn("Mac 端（laptop）", self.alerts()[0])
        self.at(23, 40)
        self.svc.heartbeat({"agent": "laptop"})
        self.svc.watchdog_tick()
        self.assertEqual(len(self.alerts()), 1)
        self.at(8, 0, day=28)
        self.svc.heartbeat({"agent": "laptop"})  # the Mac kept beating overnight
        self.at(8, 1, day=28)
        self.svc.watchdog_tick()
        self.assertEqual(len(self.alerts()), 2)
        self.assertIn("已恢复（23:40）", self.alerts()[1])

    def test_summer_time_window_and_quiet_minutes(self):
        self.clock.t = datetime(2026, 7, 1, 6, 50, tzinfo=timezone.utc).timestamp()  # 07:50 BST
        self.svc.heartbeat({"agent": "mac"})
        self.clock.t = datetime(2026, 7, 1, 7, 15, tzinfo=timezone.utc).timestamp()  # 08:15 BST
        sent = self.svc.watchdog_tick()
        self.assertEqual(len(sent), 1)
        self.assertIn("最后 07:50", sent[0])
        self.svc.heartbeat({"agent": "mac", "quietMinutes": 120})
        self.svc.watchdog_tick()  # flush recovery line
        count = len(self.alerts())
        self.clock.advance(3600)
        self.assertEqual(self.svc.watchdog_tick(), [])
        self.assertEqual(len(self.alerts()), count)
        self.svc.heartbeat({"agent": "mac", "retire": True})
        self.clock.advance(5 * 3600)
        self.assertEqual(self.svc.watchdog_tick(), [])

    def test_failed_alert_retries_after_five_minutes(self):
        self.at(10, 0)
        self.svc.heartbeat({"agent": "mac"})
        self.app.send_status = "failed_retryable"
        self.at(10, 21)
        self.assertEqual(self.svc.watchdog_tick(), [])
        self.app.send_status = "verified"
        self.at(10, 23)
        self.assertEqual(self.svc.watchdog_tick(), [])
        self.at(10, 27)
        self.assertEqual(len(self.svc.watchdog_tick()), 1)


class HealthAndRouteTests(Base):
    def test_health_fields(self):
        self.svc.sample_db()
        self.remark_write("key-health-write-01")
        self.svc.handle("POST", "/v1/jobs", {}, {"kind": "pin", "chatId": "wxid_h", "pinned": True}, "full")
        status, health, _ = self.svc.handle("GET", "/v1/health", {}, None, "read")
        self.assertEqual(status, 200)
        for field in ("loggedIn", "wxid", "ownAccountMatch", "writerReady", "writesPaused", "lanes",
                      "lastWrite", "dbLagSeconds"):
            self.assertIn(field, health)
        self.assertTrue(health["ok"])
        self.assertTrue(health["loggedIn"])
        self.assertTrue(health["writerReady"])
        self.assertEqual(health["wxid"], OWNER)
        self.assertEqual(health["lanes"]["pin"]["queued"], 1)
        self.assertEqual(health["lastWrite"]["op"], "remark")
        self.assertEqual(health["dbLagSeconds"], 0.0)
        self.assertEqual(health["quota"]["contact"]["used"], 1)
        self.app.phase = "profile_cached"
        self.svc.set_writes_paused(True, "x")
        health = self.svc.health()
        self.assertFalse(health["loggedIn"])
        self.assertFalse(health["writerReady"])
        self.assertIn("writesPaused", health["writerBlockedBy"])
        self.app.phase = "connected"
        self.app.worker_result = {"wxid": OWNER, "dbLagSeconds": 900.0, "errors": ["message_0: boom"]}
        health = self.svc.handle("GET", "/v1/health", {"fresh": "1"}, None, "read")[1]
        self.assertFalse(health["ok"])
        self.assertEqual(health["dbLagSeconds"], 900.0)
        self.assertEqual(self.app.worker_calls[-1][0], "agentx_admin_probe")

    def test_db_sample_skipped_while_bridge_busy(self):
        self.svc.sample_db()  # first sample always runs
        self.assertEqual(len(self.app.worker_calls), 1)
        self.clock.advance(100)
        with self.app.worker_lock:
            self.svc.sample_db()  # fresh enough: yields to the busy bridge
        self.assertEqual(len(self.app.worker_calls), 1)

    def test_overdue_db_sample_no_longer_skips_while_busy(self):
        self.svc.sample_db()
        self.clock.advance(2 * 120 + 1)
        self.app.worker_lock.acquire()
        try:
            self.svc.sample_db()  # overdue: queues for the bridge instead of skipping
        finally:
            self.app.worker_lock.release()
        self.assertEqual(len(self.app.worker_calls), 2)

    def test_routes(self):
        self.assertIsNone(self.svc.handle("GET", "/v1/people", {}, None, "read"))
        self.assertEqual(self.svc.handle("GET", "/v1/health", {}, None, None)[0], 401)
        self.assertEqual(self.svc.handle("POST", "/v1/jobs/control", {}, {"action": "pause"}, "read")[0], 403)
        status, data, _ = self.svc.handle("GET", "/v1/messages/readback",
                                          {"chatId": "wxid_x", "textSha256": "a" * 64, "timeoutSec": "3"},
                                          None, "read")
        self.assertEqual(status, 200)
        self.assertEqual(self.app.worker_calls[-1][1]["timeoutSec"], 3)
        self.assertEqual(self.svc.handle("GET", "/v1/messages/readback",
                                         {"chatId": "wxid_x", "textSha256": "zz"}, None, "read")[0], 400)
        self.assertEqual(self.svc.handle("GET", "/v1/quota", {}, None, "read")[1]["send"]["limit"], 20)
        self.assertEqual(self.svc.handle("GET", "/v1/agent/heartbeat", {}, None, "read")[0], 200)
        self.assertIn("admin", self.svc.capabilities())

    def test_mute_requires_user_command(self):
        blocked = self.svc.gate_http("/v1/sessions/mute", {"chatId": "1@chatroom", "muted": True},
                                     "key-mute-nocmd-0001", "full")
        self.assertEqual(blocked[0], 400)
        self.assertIsNone(self.svc.gate_http("/v1/sessions/mute",
                                             {"chatId": "1@chatroom", "muted": True, "userCommandSeq": "1793"},
                                             "key-mute-cmd-00001", "full"))

    def test_threads_start_and_stop(self):
        self.svc.start()
        self.assertEqual(len(self.svc._threads), 2)
        self.svc.handle("POST", "/v1/jobs", {}, {"kind": "send", "receiver": "filehelper", "text": "t"}, "full")
        deadline = time.time() + 300
        while time.time() < deadline and not self.app.sent:
            time.sleep(0.05)
        self.assertEqual(self.app.sent[0][0], "filehelper")
        self.svc.stop()
        self.assertEqual(self.svc._threads, [])


# ---------------------------------------------------------------------------
# bridge operations against a fake WeChatDB
# ---------------------------------------------------------------------------

class FakeWeChatDB:
    def __init__(self, root, me=OWNER):
        self.root = pathlib.Path(root)
        self.src = self.root / "db_storage"
        self.workdir = str(self.root / "work")
        os.makedirs(self.workdir, exist_ok=True)
        self.wxid = me
        self.unkeyed = []
        self.fail = set()
        self._db_files = []

    def add(self, rel, build):
        source = self.src / rel
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"encrypted")
        copy = os.path.join(self.workdir, rel.replace(os.sep, "__"))
        conn = sqlite3.connect(copy)
        build(conn)
        conn.commit()
        conn.close()
        self._db_files.append((rel, str(source), 9))
        self.write_stamp(rel)

    def write_stamp(self, rel):
        src = self._db_path(rel)
        wal = self._wal_path(rel)
        with open(os.path.join(self.workdir, rel.replace(os.sep, "__")) + ".stamp", "w") as handle:
            handle.write("%d,%f,%d,%f,%d,%d" % (2, os.path.getmtime(src), 9,
                                                os.path.getmtime(wal) if wal else 0.0, 0, 0))

    def _db_path(self, rel):
        return str(self.src / rel)

    def _wal_path(self, rel):
        wal = self._db_path(rel) + "-wal"
        return wal if os.path.exists(wal) else None

    def _message_dbs(self):
        return sorted(rel for rel, _, _ in self._db_files if "message_" in rel)

    def _open(self, rel):
        if rel in self.fail:
            raise RuntimeError("merge failed")
        self.write_stamp(rel)
        conn = sqlite3.connect(os.path.join(self.workdir, rel.replace(os.sep, "__")))
        conn.row_factory = sqlite3.Row
        return conn


def msg_table(chat):
    return "Msg_" + hashlib.md5(chat.encode("utf-8")).hexdigest()


class BridgeOpTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="agentx-admin-db-")
        self.db = FakeWeChatDB(self.dir)
        now = int(time.time())
        self.now = now

        def session(conn):
            conn.execute("CREATE TABLE SessionTable (username TEXT, last_timestamp INTEGER)")
            conn.execute("INSERT INTO SessionTable VALUES ('wxid_a', ?)", (now - 30,))

        def contact(conn):
            conn.execute("CREATE TABLE contact (username TEXT)")

        def shard(start, rows):
            def build(conn):
                conn.execute("CREATE TABLE TimeStamp (timestamp INTEGER)")
                conn.execute("INSERT INTO TimeStamp VALUES (?)", (start,))
                conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
                conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_friend')")
                conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, ?)", (OWNER,))
                for chat, items in rows.items():
                    table = msg_table(chat)
                    conn.execute(f'CREATE TABLE "{table}" (local_id INTEGER, server_id INTEGER, '
                                 'local_type INTEGER, real_sender_id INTEGER, create_time INTEGER, '
                                 'message_content BLOB, sort_seq INTEGER, status INTEGER, '
                                 'origin_source INTEGER)')
                    for item in items:
                        conn.execute(f'INSERT INTO "{table}" VALUES (?,?,?,?,?,?,?,?,?)', item)
            return build

        self.db.add(os.path.join("session", "session.db"), session)
        self.db.add(os.path.join("contact", "contact.db"), contact)
        self.db.add(os.path.join("message", "message_1.db"), shard(1700000000, {
            "wxid_a": [(1, 11, 1, 2, now - 86400 * 400, "旧消息".encode(), 1000, 2, 1)]}))
        self.db.add(os.path.join("message", "message_0.db"), shard(1767225600, {
            "wxid_a": [
                (5, 51, 1, 1, now - 60, "上午 11 点前把终稿发你。".encode(), 5000, 2, 0),
                (6, 61, 1, 2, now - 50, "上午 11 点前把终稿发你。".encode(), 6000, 2, 1),
                (7, 0, 1, 2, now - 40, "pending".encode(), 7000, 1, 1),
                (9, 91, 1, 2, now - 35, "手机上发的".encode(), 7500, 3, 2),
            ],
            "123@chatroom": [(8, 81, 1, 2, now - 20, f"{OWNER}:\n周四我讲".encode(), 8000, 2, 1)],
        }))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_db_probe_fresh_copy(self):
        before = time.time()
        result = ad.db_probe(self.db, {"ownerWxid": OWNER})
        after = time.time()
        self.assertTrue(result["ownAccountMatch"])
        self.assertEqual(result["dbLagSeconds"], 0.0)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["writeShard"], "message/message_0.db")
        newest = self.now - 30
        self.assertEqual(result["newestMessageTime"], newest)
        # its age when the probe ran, rounded to 0.1 s
        self.assertGreaterEqual(result["newestMessageAgeSeconds"], round(before - newest, 1))
        self.assertLessEqual(result["newestMessageAgeSeconds"], round(after - newest, 1))
        self.assertEqual(len(result["files"]), 4)

    def test_db_probe_stale_copy_and_unkeyed(self):
        rel = os.path.join("message", "message_0.db")
        wal = self.db._db_path(rel) + "-wal"
        pathlib.Path(wal).write_bytes(b"x")
        old = time.time() - 600
        os.utime(self.db._db_path(rel), (old, old))
        os.utime(wal, (old, old))
        self.db.write_stamp(rel)  # the copy reflects the source as of 10 minutes ago
        os.utime(wal, None)       # Weixin wrote again just now
        self.db.fail.add(rel)
        self.db.unkeyed.append(os.path.join("message", "message_1.db"))
        result = ad.db_probe(self.db, {"ownerWxid": "wxid_other"})
        self.assertFalse(result["ownAccountMatch"])
        self.assertGreater(result["dbLagSeconds"], 500)
        self.assertEqual(len(result["errors"]), 2)
        self.assertIn("unkeyed", " ".join(result["errors"]))

    def test_send_readback_finds_own_message_only(self):
        digest = sha("上午 11 点前把终稿发你。")
        result = ad.send_readback(self.db, {"chatId": "wxid_a", "textSha256": digest, "afterSeq": 4000})
        self.assertTrue(result["found"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["seq"], 6000)  # not 5000: that row is the friend's
        self.assertEqual(result["messageShard"], "message/message_0.db")
        pending = ad.send_readback(self.db, {"chatId": "wxid_a", "textSha256": sha("pending"),
                                             "afterSeq": 1})
        self.assertTrue(pending["found"])
        self.assertFalse(pending["verified"])  # not server-confirmed yet
        phone = ad.send_readback(self.db, {"chatId": "wxid_a", "textSha256": sha("手机上发的"),
                                           "afterSeq": 1})
        self.assertTrue(phone["verified"])  # status 3 = synced from the phone
        self.assertFalse(phone["sentFromThisPc"])
        self.assertTrue(result["sentFromThisPc"])
        group = ad.send_readback(self.db, {"chatId": "123@chatroom", "textSha256": sha("周四我讲"),
                                           "sinceTime": self.now - 100})
        self.assertEqual(group["seq"], 8000)
        clock, sleeps = Clock(), []
        stepped = types.SimpleNamespace(time=time.time, monotonic=clock, perf_counter=clock,
                                        sleep=lambda s: (sleeps.append(s), clock.advance(s)))
        with mock.patch.object(ad, "time", stepped):
            missing = ad.send_readback(self.db, {"chatId": "wxid_a", "textSha256": sha("nope"),
                                                 "afterSeq": 1, "timeoutSec": 1})
        self.assertFalse(missing["found"])
        self.assertEqual(missing["polls"], 3)  # at 0, 0.5 and 1 s, then it gives up
        self.assertEqual(sleeps, [0.5, 0.5])
        with self.assertRaises(ValueError):
            ad.send_readback(self.db, {"chatId": "wxid_a", "textSha256": "abc"})


# ---------------------------------------------------------------------------
# HTTP integration with the real gateway Handler (wiring as documented)
# ---------------------------------------------------------------------------

def _load_gateway():
    try:
        import psutil  # noqa: F401
    except ImportError:
        return None
    spec = importlib.util.spec_from_file_location("gateway_for_admin_test", APP / "gateway.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GATEWAY = _load_gateway()


@unittest.skipIf(GATEWAY is None, "psutil/gateway not importable here")
class GatewayWiringTests(unittest.TestCase):
    FULL = "f" * 40
    READ = "r" * 40

    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp(prefix="agentx-admin-gw-"))
        app = GATEWAY.GatewayState({"allowLegacyUiWrites": False})
        app.phase = "connected"
        app.account = OWNER
        app.admin = ad.AdminService(app, home=self.home, config={})
        self.app = app

        class Wired(GATEWAY.Handler):
            def _json(self, status, payload, extra_headers=None):
                self._captured = (status, payload)
                return super()._json(status, payload, extra_headers)

            def do_GET(self):
                parsed = urlparse(self.path)
                query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
                routed = self.app.admin.handle("GET", parsed.path, query, None, self._auth_role(), self.headers)
                if routed is not None:
                    return self._json(*routed)
                return super().do_GET()

            def do_POST(self):
                parsed = urlparse(self.path)
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.rfile = io.BytesIO(raw)
                body = json.loads(raw or b"{}")
                role = self._auth_role()
                admin = self.app.admin
                routed = admin.handle("POST", parsed.path, {}, body, role, self.headers)
                if routed is not None:
                    return self._json(*routed)
                if parsed.path in ad.WRITE_PATHS and role == "full":
                    key = self.headers.get("Idempotency-Key") or body.get("idempotencyKey")
                    blocked = admin.gate_http(parsed.path, body, key, role)
                    if blocked is not None:
                        return self._json(*blocked)
                    self._captured = None
                    try:
                        return super().do_POST()
                    finally:
                        if self._captured:
                            admin.complete_http(parsed.path, body, key, *self._captured, role)
                return super().do_POST()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Wired)
        self.server.app = app
        self.server.api_key = self.FULL
        self.server.read_api_key = self.READ
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.app.admin.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    def call(self, method, path, body=None, key=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Authorization", "Bearer " + (key or self.FULL))
        request.add_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return response.status, json.loads(response.read()), dict(response.headers)
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read() or b"{}")
            headers = dict(exc.headers)
            exc.close()
            return exc.code, payload, headers

    def test_pause_then_writes_423_over_http(self):
        status, _, _ = self.call("POST", "/v1/admin/writes", {"paused": True, "reason": "test"}, key=self.READ)
        self.assertEqual(status, 403)
        # not paused yet: the write gets as far as the writer, which is off here
        status, payload, _ = self.call("POST", "/v1/contacts/remark", {"username": "wxid_a", "remark": "x"},
                                       headers={"Idempotency-Key": "http-remark-key-0000"})
        self.assertEqual(status, 503)
        status, payload, _ = self.call("POST", "/v1/admin/writes", {"paused": True, "reason": "test"})
        self.assertEqual(status, 200)
        status, payload, _ = self.call("POST", "/v1/contacts/remark", {"username": "wxid_a", "remark": "x"},
                                       headers={"Idempotency-Key": "http-remark-key-0001"})
        self.assertEqual(status, 423)
        status, _, _ = self.call("POST", "/v1/messages/text", {"receiver": "wxid_a", "text": "hi",
                                                                "textSha256": sha("hi")},
                                 headers={"Idempotency-Key": "http-send-key-00001"})
        self.assertEqual(status, 423)
        # filehelper passes the switch; the legacy writer itself is disabled here -> 503.
        status, payload, _ = self.call("POST", "/v1/messages/text", {"receiver": "filehelper", "text": "hi",
                                                                      "textSha256": sha("hi")},
                                       headers={"Idempotency-Key": "http-filehelper-0001"})
        self.assertEqual(status, 503)
        status, health, _ = self.call("GET", "/v1/health", key=self.READ)
        self.assertEqual(status, 200)
        self.assertTrue(health["writesPaused"])
        self.assertEqual(health["lastWrite"]["status"], "failed_retryable")
        status, op, _ = self.call("GET", "/v1/ops?key=http-filehelper-0001", key=self.READ)
        self.assertEqual(op["status"], "failed_retryable")
        self.call("POST", "/v1/admin/writes", {"paused": False})
        status, payload, _ = self.call("POST", "/v1/contacts/remark", {"username": "wxid_a", "remark": "x"},
                                       headers={"Idempotency-Key": "http-remark-key-0002"})
        self.assertEqual(status, 503)  # writer disabled, slot refunded
        status, payload, _ = self.call("POST", "/v1/contacts/remark", {"username": "wxid_b", "remark": "y"},
                                       headers={"Idempotency-Key": "http-remark-key-0003"})
        self.assertEqual(status, 503)  # not 429: the failed attempt touched no UI

    def test_quota_429_with_retry_after(self):
        admin = self.app.admin
        for n in range(20):
            key = f"http-quota-fill-{n:04d}"
            admin.gate("send", f"wxid_q{n}", key, {"text": "x"})
            admin.complete("send", f"wxid_q{n}", key, 200, {"status": "verified"})
        status, payload, headers = self.call("POST", "/v1/messages/text",
                                             {"receiver": "wxid_q99", "text": "hi", "textSha256": sha("hi")},
                                             headers={"Idempotency-Key": "http-quota-over-001"})
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)
        status, payload, _ = self.call("POST", "/v1/messages/text",
                                       {"receiver": "9@chatroom", "text": "hi", "textSha256": sha("hi")},
                                       headers={"Idempotency-Key": "http-group-noconf-1"})
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
