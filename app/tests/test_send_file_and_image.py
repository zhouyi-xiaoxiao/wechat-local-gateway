"""Tests for sending images and files via POST /v1/messages/file and /v1/messages/image."""

import base64
import contextlib
import hashlib
import http.client
import importlib.util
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

_LIVE_HOME = pathlib.Path(__file__).resolve().parents[2]
if not os.environ.get("WECHAT_GATEWAY_HOME"):
    os.environ["WECHAT_GATEWAY_HOME"] = tempfile.mkdtemp(prefix="file-send-test-home-")
if pathlib.Path(os.environ["WECHAT_GATEWAY_HOME"]).resolve() == _LIVE_HOME:
    raise RuntimeError("refusing to run tests against live gateway home")

APP = pathlib.Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import bridge_worker  # noqa: E402
import agentx_admin  # noqa: E402

try:
    import psutil  # noqa: F401
    SPEC = importlib.util.spec_from_file_location("gateway_file_tests", APP / "gateway.py")
    gateway = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(gateway)
except ImportError:  # pragma: no cover
    gateway = None


PNG_SAMPLE = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
PDF_SAMPLE = b"%PDF-1.4\n%sample\n%%EOF\n"


class BridgeImageReadbackTests(unittest.TestCase):
    def _make_msg_db(self, rows):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            'CREATE TABLE "Msg_test" ('
            "local_id INTEGER, server_id INTEGER, local_type INTEGER, "
            "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
            "sort_seq INTEGER, status INTEGER, origin_source INTEGER)"
        )
        for row in rows:
            conn.execute(
                'INSERT INTO "Msg_test" VALUES (?,?,?,?,?,?,?,?,?)', row
            )
        conn.commit()
        return conn

    def test_image_message_info_parses_md5_and_originsourcemd5(self):
        md5_a = "a" * 32
        md5_b = "b" * 32
        xml = f'<msg><img length="1234" hdlength="5678" md5="{md5_a}" originsourcemd5="{md5_b}"/></msg>'
        info = bridge_worker._image_message_info(xml)
        self.assertEqual(info["md5"], md5_a)
        self.assertEqual(info["originSourceMd5"], md5_b)
        self.assertEqual(info["length"], 1234)
        self.assertEqual(info["hdLength"], 5678)

    def test_file_send_readback_verifies_image_by_originsourcemd5(self):
        staged_md5 = hashlib.md5(PNG_SAMPLE).hexdigest()
        reencoded_md5 = "c" * 32
        xml = f'<msg><img length="512" md5="{reencoded_md5}" originsourcemd5="{staged_md5}"/></msg>'
        conn = self._make_msg_db([
            (101, 90001, 3, 1, 1700000100, xml, 500, 2, 1),
        ])

        @contextlib.contextmanager
        def fake_shards(db, receiver, only=None):
            yield [("message/message_0.db", conn)], "Msg_test"

        with mock.patch.object(bridge_worker, "_message_write_shard", return_value="message/message_0.db"), \
             mock.patch.object(bridge_worker, "_open_message_shards", side_effect=fake_shards):
            res = bridge_worker._file_send_readback(object(), "filehelper", "shot.png", staged_md5, 400, wait=0.1)
        self.assertTrue(res["verified"])
        self.assertEqual(res["kind"], "image")
        self.assertEqual(res["matchedBy"], "md5")
        self.assertEqual(res["serverId"], "90001")
        self.assertEqual(res["sortSeq"], 500)

    def test_file_send_readback_verifies_reencoded_image_after_baseline(self):
        staged_md5 = hashlib.md5(PNG_SAMPLE).hexdigest()
        reencoded_md5 = "d" * 32
        xml = f'<msg><img length="512" md5="{reencoded_md5}"/></msg>'
        conn = self._make_msg_db([
            (102, 90002, 3, 1, 1700000200, xml, 600, 2, 1),
        ])

        @contextlib.contextmanager
        def fake_shards(db, receiver, only=None):
            yield [("message/message_0.db", conn)], "Msg_test"

        with mock.patch.object(bridge_worker, "_message_write_shard", return_value="message/message_0.db"), \
             mock.patch.object(bridge_worker, "_open_message_shards", side_effect=fake_shards):
            res = bridge_worker._file_send_readback(object(), "filehelper", "shot.jpg", staged_md5, 500, wait=0.1)
        self.assertTrue(res["verified"])
        self.assertEqual(res["kind"], "image")
        self.assertEqual(res["matchedBy"], "image_origin_after_baseline")
        self.assertEqual(res["imageMd5"], reencoded_md5)

    def test_file_send_readback_rejects_ambiguous_multiple_reencoded_images(self):
        staged_md5 = hashlib.md5(PNG_SAMPLE).hexdigest()
        xml1 = f'<msg><img length="512" md5="{"1" * 32}"/></msg>'
        xml2 = f'<msg><img length="512" md5="{"2" * 32}"/></msg>'
        conn = self._make_msg_db([
            (104, 90004, 3, 1, 1700000400, xml1, 610, 2, 1),
            (105, 90005, 3, 1, 1700000401, xml2, 620, 2, 1),
        ])

        @contextlib.contextmanager
        def fake_shards(db, receiver, only=None):
            yield [("message/message_0.db", conn)], "Msg_test"

        with mock.patch.object(bridge_worker, "_message_write_shard", return_value="message/message_0.db"), \
             mock.patch.object(bridge_worker, "_open_message_shards", side_effect=fake_shards):
            res = bridge_worker._file_send_readback(object(), "filehelper", "shot.png", staged_md5, 600, wait=0.05)
        self.assertFalse(res["verified"])

    def test_file_send_readback_still_requires_exact_md5_for_documents(self):
        staged_md5 = hashlib.md5(PDF_SAMPLE).hexdigest()
        wrong_md5 = "e" * 32
        xml = f"<msg><appmsg><title>doc.pdf</title><type>6</type><md5>{wrong_md5}</md5></appmsg></msg>"
        conn = self._make_msg_db([
            (103, 90003, 49, 1, 1700000300, xml, 700, 2, 1),
        ])

        @contextlib.contextmanager
        def fake_shards(db, receiver, only=None):
            yield [("message/message_0.db", conn)], "Msg_test"

        with mock.patch.object(bridge_worker, "_message_write_shard", return_value="message/message_0.db"), \
             mock.patch.object(bridge_worker, "_open_message_shards", side_effect=fake_shards):
            res = bridge_worker._file_send_readback(object(), "filehelper", "doc.pdf", staged_md5, 600, wait=0.05)
        self.assertFalse(res["verified"])


@unittest.skipIf(gateway is None, "psutil not installed")
class GatewayFileAndImageSendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gw-file-send-")
        self.home = pathlib.Path(self.tmp.name)
        self.orig_home = gateway.RUNTIME_HOME
        self.orig_root = gateway.FILE_SEND_ROOT
        gateway.RUNTIME_HOME = self.home
        gateway.FILE_SEND_ROOT = self.home / "native-files" / "uploads"
        (self.home / "state").mkdir(parents=True, exist_ok=True)
        self.state = gateway.GatewayState({
            "bind": "127.0.0.1", "port": 0, "ownerWxid": "wxid_owner0000001",
            "allowLegacyUiWrites": True,
        })
        self.state.phase = "connected"
        self.state.account = "wxid_owner0000001"
        self.state.archive = gateway.Archive(self.home / "state" / "archive.sqlite3")
        self.state.admin = agentx_admin.AdminService(self.state, home=self.home, config={"ownerWxid": "wxid_owner0000001", "sendDailyLimit": 20})
        self.state.admin._owner_state = lambda: ("wxid_owner0000001", True)
        self.worker_calls = []

        def fake_worker(operation, payload=None, timeout=90):
            self.worker_calls.append((operation, dict(payload or {})))
            if operation == "send_file":
                staged = pathlib.Path(payload["path"])
                self.assertTrue(staged.is_file(), "staged file must exist during worker call")
                return {
                    "receiver": payload["receiver"],
                    "fileName": payload["fileName"],
                    "size": staged.stat().st_size,
                    "sha256": payload["sha256"],
                    "md5": hashlib.md5(staged.read_bytes()).hexdigest(),
                    "verified": True,
                    "dispatched": True,
                    "readback": {
                        "verified": True,
                        "kind": "image" if payload["fileName"].endswith(".png") else "file",
                        "localId": 42,
                        "serverId": "888888",
                        "sortSeq": 123456789,
                        "createTime": 1700000500,
                        "messageShard": "message/message_0.db",
                    },
                }
            raise AssertionError(f"unexpected worker op: {operation}")

        self.state._worker = fake_worker
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        self.server.app = self.state
        self.server.api_key = "f" * 40
        self.server.read_api_key = "r" * 40
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        gateway.RUNTIME_HOME = self.orig_home
        gateway.FILE_SEND_ROOT = self.orig_root
        self.tmp.cleanup()

    def _post(self, path, body, *, key=None, headers=None, api_key=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        hdrs = {
            "Authorization": "Bearer " + (api_key or self.server.api_key),
            "Content-Type": "application/json",
        }
        if key:
            hdrs["Idempotency-Key"] = key
        if headers:
            hdrs.update(headers)
        raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body
        conn.request("POST", path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    def test_capabilities_report_files_and_images_when_connected(self):
        caps = self.state.capabilities()
        self.assertTrue(caps["write"]["files"])
        self.assertTrue(caps["write"]["images"])
        self.assertIn("png", caps["write"]["imageExtensions"])
        self.assertIn("pdf", caps["write"]["fileExtensions"])

    def test_send_image_verified_and_cleans_up_staged_file(self):
        sha = hashlib.sha256(PNG_SAMPLE).hexdigest()
        key = "img-send-test-" + "a" * 16
        status, data = self._post(
            "/v1/messages/image",
            {
                "receiver": "filehelper",
                "fileName": "screenshot.png",
                "contentBase64": base64.b64encode(PNG_SAMPLE).decode("ascii"),
            },
            key=key,
            headers={"X-File-SHA256": sha},
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(data["status"], "verified")
        self.assertTrue(data["verified"])
        self.assertEqual(data["seq"], 123456789)
        self.assertEqual(data["serverId"], "888888")
        self.assertEqual(len(self.worker_calls), 1)
        op, payload = self.worker_calls[0]
        self.assertEqual(op, "send_file")
        self.assertTrue(payload["allowImages"])
        self.assertTrue(payload["allowWeixin4"])
        # Staged file must be cleaned up after completion
        self.assertFalse(pathlib.Path(payload["path"]).exists())

        # Replay with same key returns cached result without calling worker again
        status2, data2 = self._post(
            "/v1/messages/image",
            {
                "receiver": "filehelper",
                "fileName": "screenshot.png",
                "contentBase64": base64.b64encode(PNG_SAMPLE).decode("ascii"),
                "fileSha256": sha,
            },
            key=key,
        )
        self.assertEqual(status2, 200)
        self.assertTrue(data2["replayed"])
        self.assertEqual(len(self.worker_calls), 1)

    def test_image_endpoint_rejects_non_image_file(self):
        sha = hashlib.sha256(PDF_SAMPLE).hexdigest()
        status, data = self._post(
            "/v1/messages/image",
            {
                "receiver": "filehelper",
                "fileName": "report.pdf",
                "contentBase64": base64.b64encode(PDF_SAMPLE).decode("ascii"),
                "fileSha256": sha,
            },
            key="img-reject-pdf-" + "b" * 16,
        )
        self.assertEqual(status, 400)
        self.assertIn("image", data["error"].lower())
        self.assertEqual(len(self.worker_calls), 0)

    def test_file_endpoint_sends_pdf_and_requires_group_confirmation(self):
        sha = hashlib.sha256(PDF_SAMPLE).hexdigest()
        status_no_conf, _ = self._post(
            "/v1/messages/file",
            {
                "receiver": "90000000001@chatroom",
                "fileName": "report.pdf",
                "contentBase64": base64.b64encode(PDF_SAMPLE).decode("ascii"),
                "fileSha256": sha,
            },
            key="file-group-noconf-" + "c" * 16,
        )
        self.assertEqual(status_no_conf, 400)

        status_ok, data_ok = self._post(
            "/v1/messages/file",
            {
                "receiver": "90000000001@chatroom",
                "fileName": "report.pdf",
                "contentBase64": base64.b64encode(PDF_SAMPLE).decode("ascii"),
                "fileSha256": sha,
                "confirmation": "owner approved",
            },
            key="file-group-ok-" + "d" * 16,
        )
        self.assertEqual(status_ok, 200, data_ok)
        self.assertEqual(data_ok["status"], "verified")

    def test_bad_sha256_and_key_conflict_rejected(self):
        sha = hashlib.sha256(PNG_SAMPLE).hexdigest()
        status_bad, _ = self._post(
            "/v1/messages/file",
            {
                "receiver": "filehelper",
                "fileName": "a.png",
                "contentBase64": base64.b64encode(PNG_SAMPLE).decode("ascii"),
                "fileSha256": "0" * 64,
            },
            key="file-bad-sha-" + "e" * 16,
        )
        self.assertEqual(status_bad, 400)

        key = "file-conflict-" + "f" * 16
        s1, _ = self._post(
            "/v1/messages/file",
            {
                "receiver": "filehelper",
                "fileName": "a.png",
                "contentBase64": base64.b64encode(PNG_SAMPLE).decode("ascii"),
                "fileSha256": sha,
            },
            key=key,
        )
        self.assertEqual(s1, 200)
        s2, _ = self._post(
            "/v1/messages/file",
            {
                "receiver": "filehelper",
                "fileName": "b.pdf",
                "contentBase64": base64.b64encode(PDF_SAMPLE).decode("ascii"),
                "fileSha256": hashlib.sha256(PDF_SAMPLE).hexdigest(),
            },
            key=key,
        )
        self.assertEqual(s2, 400)

    def test_respond_async_returns_202_and_completes_outbound(self):
        sha = hashlib.sha256(PNG_SAMPLE).hexdigest()
        key = "file-async-" + "g" * 16
        status, data = self._post(
            "/v1/messages/image",
            {
                "receiver": "filehelper",
                "fileName": "async.png",
                "contentBase64": base64.b64encode(PNG_SAMPLE).decode("ascii"),
                "fileSha256": sha,
            },
            key=key,
            headers={"Prefer": "respond-async"},
        )
        self.assertEqual(status, 202, data)
        for _ in range(30):
            rec = self.state.archive.get_send(key)
            if rec["status"] != "pending":
                break
            time.sleep(0.05)
        self.assertEqual(rec["status"], "verified")


    def test_image_endpoint_rejects_fake_png_magic_and_reserved_windows_names(self):
        fake_png = b"not a real png image"
        s1, d1 = self._post(
            "/v1/messages/image",
            {
                "receiver": "filehelper",
                "fileName": "fake.png",
                "contentBase64": base64.b64encode(fake_png).decode("ascii"),
                "fileSha256": hashlib.sha256(fake_png).hexdigest(),
            },
            key="img-fake-magic-" + "h" * 16,
        )
        self.assertEqual(s1, 400)
        self.assertIn("header", d1["error"].lower())

        for idx, bad_name in enumerate(("CON.txt", "CON .txt", "COM1..txt", "CON.foo.txt")):
            s2, _ = self._post(
                "/v1/messages/file",
                {
                    "receiver": "filehelper",
                    "fileName": bad_name,
                    "contentBase64": base64.b64encode(b"hi").decode("ascii"),
                    "fileSha256": hashlib.sha256(b"hi").hexdigest(),
                },
                key=f"file-reserved-{idx}-" + "i" * 16,
            )
            self.assertEqual(s2, 400, f"expected 400 for {bad_name}")

    def test_oversized_content_length_returns_413(self):
        orig_max = gateway.FILE_UPLOAD_BODY_MAX_BYTES
        gateway.FILE_UPLOAD_BODY_MAX_BYTES = 64
        try:
            s, _ = self._post(
                "/v1/messages/file",
                {
                    "receiver": "filehelper",
                    "fileName": "a.txt",
                    "contentBase64": base64.b64encode(b"x" * 100).decode("ascii"),
                    "fileSha256": hashlib.sha256(b"x" * 100).hexdigest(),
                },
                key="file-413-limit-" + "j" * 16,
            )
            self.assertEqual(s, 413)
        finally:
            gateway.FILE_UPLOAD_BODY_MAX_BYTES = orig_max


if __name__ == "__main__":
    unittest.main()
