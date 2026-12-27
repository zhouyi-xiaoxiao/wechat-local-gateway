"""Wave-2 integration (2026-10-28): gateway routes, admission gate, bridge dispatch.

Run in a staging copy with WECHAT_GATEWAY_HOME pointing at a temp directory.
Every test gives its GatewayState a private AdminService home, so rate-limit
and kill-switch state never leaks between tests.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
import uuid
from unittest import mock

# Fix 2026-10-28 (GW4 audit): importing gateway/bridge_worker with no
# WECHAT_GATEWAY_HOME made them use the live gateway home, so test sends
# landed in the live state/wechat-archive.sqlite3.  Never again: default to a
# temp home, and refuse to run against the live install.
_LIVE_HOME = pathlib.Path(__file__).resolve().parents[2]
if not os.environ.get("WECHAT_GATEWAY_HOME"):
    os.environ["WECHAT_GATEWAY_HOME"] = tempfile.mkdtemp(prefix="gateway-test-home-")
if pathlib.Path(os.environ["WECHAT_GATEWAY_HOME"]).resolve() == _LIVE_HOME:
    raise RuntimeError("refusing to run tests with WECHAT_GATEWAY_HOME set to the live gateway home")

ROOT = pathlib.Path(__file__).resolve().parent
APP = ROOT.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

try:
    import psutil  # noqa: F401
    SPEC = importlib.util.spec_from_file_location("gateway_wave2", APP / "gateway.py")
    gateway = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(gateway)
except ImportError:  # pragma: no cover - psutil only on the gateway host
    gateway = None

BRIDGE_SPEC = importlib.util.spec_from_file_location("bridge_worker_wave2", APP / "bridge_worker.py")
bridge = importlib.util.module_from_spec(BRIDGE_SPEC)
BRIDGE_SPEC.loader.exec_module(bridge)

import agentx_admin  # noqa: E402

OWNER = "wxid_owner0000001"


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@unittest.skipIf(gateway is None, "psutil/gateway not importable here")
class PriorityLockTests(unittest.TestCase):
    def test_waiters_are_served_by_priority_then_arrival(self):
        lock = gateway.PriorityWorkerLock()
        self.assertTrue(lock.acquire(priority="read"))
        order, threads = [], []

        def wait(name, tag):
            self.assertTrue(lock.acquire(timeout=300, priority=name))
            order.append(tag)
            lock.release()

        for name, tag in (("bulk", "bulk"), ("read", "read1"), ("send", "send"),
                          ("hook", "hook"), ("read", "read2"), ("ui", "ui")):
            thread = threading.Thread(target=wait, args=(name, tag))
            thread.start()
            threads.append(thread)
            deadline = time.monotonic() + 300
            while time.monotonic() < deadline and sum(lock.snapshot()["waiting"].values()) < len(threads):
                time.sleep(0.01)  # queued before the next one arrives
        lock.release()
        for thread in threads:
            thread.join(300)
        self.assertEqual(order, ["send", "ui", "hook", "read1", "read2", "bulk"])

    def test_timeout_leaves_queue_clean(self):
        lock = gateway.PriorityWorkerLock()
        lock.acquire()
        self.assertFalse(lock.acquire(timeout=0.1, priority="send"))
        self.assertEqual(lock.snapshot()["waiting"], {})
        lock.release()
        self.assertTrue(lock.acquire(timeout=0.1, priority="bulk"))
        lock.release()
        self.assertFalse(lock.locked())


@unittest.skipIf(gateway is None, "psutil/gateway not importable here")
class Wave2GatewayTests(unittest.TestCase):
    FULL, READ = "f" * 40, "r" * 40

    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp(prefix="wave2-wiring-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.calls = []
        self.results = []

    def worker(self, operation, payload=None, timeout=90, **kwargs):
        self.calls.append((operation, payload, timeout))
        if self.results:
            outcome = self.results.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return {"verified": True, "changed": True, "data": [], "count": 0}

    def serve(self, config=None, *, phase="connected"):
        config = dict(config or {})
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211, **config})
        state.phase = phase
        state.account = OWNER
        state.allow_legacy_ui_writes = True
        state._worker = self.worker
        state.admin = agentx_admin.AdminService(state, home=self.home, config=config)
        for kind in ("pin", "remark", "labels", "phone", "labelCreate"):
            state.admin.register_executor(
                kind, (lambda op: lambda payload, key: state.agentx_write(op, payload, key, direct=False))(kind))
        state.managed_labels = gateway.ManagedLabels(self.home / "managed.json", config)
        server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        server.app = state
        server.api_key = self.FULL
        server.read_api_key = self.READ
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(state.admin.stop)
        return server, state

    def call(self, server, path, body=None, *, key=None, idem=None, method=None):
        headers = {"Authorization": "Bearer " + (key or self.FULL)}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
            if idem:
                headers["Idempotency-Key"] = idem
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", data=data,
                                         headers=headers, method=method or ("POST" if body is not None else "GET"))
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return response.status, json.loads(response.read()), dict(response.headers)
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read() or b"{}")
            headers = dict(exc.headers)
            exc.close()
            return exc.code, payload, headers

    @staticmethod
    def key(prefix="k"):
        return f"{prefix}-{uuid.uuid4().hex}"

    WRITES = [
        ("/v1/sessions/pin", {"chatId": "wxid_a", "pinned": True}),
        ("/v1/contacts/remark", {"username": "wxid_a", "remark": "x"}),
        ("/v1/contacts/labels", {"username": "wxid_a", "add": ["微信助理测试"]}),
        ("/v1/contacts/phone", {"username": "wxid_a", "phones": ["12345678901"]}),
        ("/v1/contacts/phones", {"username": "wxid_a", "phones": ["12345678901"]}),
        ("/v1/labels", {"name": "托管标签", "viaUsername": "wxid_a"}),
        ("/v1/sessions/mute", {"chatId": "1@chatroom", "muted": True, "confirmation": "USER_COMMAND",
                               "userCommandSeq": "s:1:0:1"}),
        ("/v1/messages/text-at", {"groupId": "1@chatroom", "text": "hi", "atUsernames": ["wxid_a"],
                                  "confirmation": "USER_COMMAND"}),
        ("/v1/messages/text", {"receiver": "wxid_a", "text": "hi", "textSha256": sha("hi")}),
        ("/v1/groups", {"members": [{"username": "wxid_a", "query": "a", "expectedName": "A"}],
                        "confirmation": "EXECUTE"}),
    ]

    def test_pause_blocks_every_write_route_with_423(self):
        server, _ = self.serve()
        status, _, _ = self.call(server, "/v1/admin/writes", {"paused": True, "reason": "test"})
        self.assertEqual(status, 200)
        for path, body in self.WRITES:
            status, payload, _ = self.call(server, path, body, idem=self.key())
            self.assertEqual((status, payload.get("blockedBy")), (423, "writesPaused"), path)
        self.assertEqual(self.calls, [])
        # read key never writes, even when not paused
        self.call(server, "/v1/admin/writes", {"paused": False})
        for path, body in self.WRITES:
            self.assertEqual(self.call(server, path, body, key=self.READ, idem=self.key())[0], 403, path)
        self.assertEqual(self.calls, [])

    def test_owner_mismatch_freezes_writes(self):
        server, state = self.serve({"ownerWxid": OWNER})
        state.account = "wxid_someone_else"
        status, payload, _ = self.call(server, "/v1/sessions/pin", {"chatId": "wxid_a", "pinned": True},
                                       idem=self.key())
        self.assertEqual((status, payload.get("blockedBy")), (423, "owner"))
        self.assertEqual(self.calls, [])

    def test_user_command_paths_need_confirmation(self):
        server, _ = self.serve()
        mute = {"chatId": "1@chatroom", "muted": True, "userCommandSeq": "s:1:0:1"}
        self.assertEqual(self.call(server, "/v1/sessions/mute", mute, idem=self.key())[0], 400)
        self.assertEqual(self.call(server, "/v1/sessions/mute", dict(mute, confirmation="yes"),
                                   idem=self.key())[0], 400)
        no_seq = {"chatId": "1@chatroom", "muted": True, "confirmation": "USER_COMMAND"}
        self.assertEqual(self.call(server, "/v1/sessions/mute", no_seq, idem=self.key())[0], 400)
        at = {"groupId": "1@chatroom", "text": "hi", "atUsernames": ["wxid_a"]}
        self.assertEqual(self.call(server, "/v1/messages/text-at", at, idem=self.key())[0], 400)
        self.assertEqual(self.calls, [])
        # GW24 fix: a made-up seq is refused (403) before any UI
        self.results.append({"ok": False, "reason": "no filehelper message at this seq"})
        status, payload, _ = self.call(server, "/v1/sessions/mute", dict(mute, confirmation="USER_COMMAND"),
                                       idem=self.key())
        self.assertEqual((status, payload["blockedBy"]), (403, "userCommand"))
        self.assertEqual(self.calls[-1][0], "agentx_command_check")
        self.results.append({"ok": True, "seq": "s:1:0:1"})
        first_key = self.key()
        status, payload, _ = self.call(server, "/v1/sessions/mute", dict(mute, confirmation="USER_COMMAND"),
                                       idem=first_key)
        self.assertEqual((status, payload["status"]), (200, "verified"))
        operation, sent, timeout = self.calls[-1]
        self.assertEqual(operation, "agentx_mute")
        self.assertEqual(sent, {"chatId": "1@chatroom", "muted": True, "explicitUserCommand": True,
                                "userCommandSeq": "s:1:0:1"})
        # one command, one write: another key reusing the seq is refused
        self.results.append({"ok": True, "seq": "s:1:0:1"})
        status, payload, _ = self.call(server, "/v1/sessions/mute",
                                       dict(mute, muted=True, confirmation="USER_COMMAND", chatId="2@chatroom"),
                                       idem=self.key())
        self.assertEqual((status, payload["blockedBy"]), (403, "userCommand"))
        # mute is never queueable
        status, payload, _ = self.call(server, "/v1/jobs", {"kind": "mute", "payload": mute}, idem=self.key())
        self.assertEqual(status, 400)

    def test_send_at_counts_as_send_and_not_live_verified_is_503(self):
        server, state = self.serve()
        self.results.append({"groupId": "1@chatroom", "verified": False, "dispatchAttempted": False,
                             "stage": "not_live_verified", "httpStatus": 503})
        body = {"groupId": "1@chatroom", "text": "hi", "atUsernames": ["wxid_a"], "confirmation": "USER_COMMAND"}
        status, payload, _ = self.call(server, "/v1/messages/text-at", body, idem=self.key())
        self.assertEqual((status, payload["stage"]), (503, "not_live_verified"))
        self.assertEqual(self.calls[-1][0], "agentx_send_at")
        self.assertEqual(self.calls[-1][2], 180)
        self.assertFalse(state.send_in_progress.is_set())
        # The slot is given back just after the response is written: wait for that, not for a fixed time.
        deadline = time.monotonic() + 60
        while state.admin.quota_state()["send"]["used"] and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(state.admin.quota_state()["send"]["used"], 0)  # refunded: nothing was dispatched
        for n in range(20):
            k = f"fill-quota-key-{n:04d}"
            state.admin.gate("send", f"wxid_q{n}", k, {"text": "x"})
            state.admin.complete("send", f"wxid_q{n}", k, 200, {"status": "verified"})
        status, payload, headers = self.call(server, "/v1/messages/text-at", body, idem=self.key())
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)

    def test_contact_writes_rate_limited_and_validation_never_takes_a_slot(self):
        server, _ = self.serve()
        bad = {"username": "wxid_a", "remark": "a\nb"}
        self.assertEqual(self.call(server, "/v1/contacts/remark", bad, idem=self.key())[0], 400)
        self.assertEqual(self.call(server, "/v1/contacts/remark", {"username": "wxid_a", "remark": "ok"},
                                   idem=self.key())[0], 200)
        status, payload, headers = self.call(server, "/v1/contacts/phone",
                                             {"username": "wxid_b", "phones": ["123"]}, idem=self.key())
        self.assertEqual((status, payload.get("blockedBy")), (429, "rateLimit"))
        self.assertIn("Retry-After", headers)
        # D25: a pin has its own budget and no 8 s contact interval
        self.assertEqual(self.call(server, "/v1/sessions/pin", {"chatId": "wxid_b", "pinned": True},
                                   idem=self.key())[0], 200)

    def test_key_reuse_is_409_without_touching_the_ledger_status(self):
        server, _ = self.serve({"agentxAdmin": {"contactMinIntervalSeconds": 0}})
        key = self.key("pin")
        self.results.append({"chatId": "wxid_a", "verified": True, "changed": True, "before": False, "after": True})
        self.assertEqual(self.call(server, "/v1/sessions/pin", {"chatId": "wxid_a", "pinned": True}, idem=key)[0], 200)
        status, payload, _ = self.call(server, "/v1/sessions/pin", {"chatId": "wxid_a", "pinned": False}, idem=key)
        self.assertEqual((status, payload["status"]), (409, "key_conflict"))
        status, op, _ = self.call(server, "/v1/ops?key=" + key, key=self.READ)
        self.assertEqual((status, op["status"], op["ledger"]), (200, "verified", "agentx-admin"))

    def test_labels_get_managed_ids_and_queue_never_allows_existing(self):
        server, state = self.serve({"agentxAdmin": {"contactMinIntervalSeconds": 0}})
        state.managed_labels.add(13, "微信助理测试", "test")
        state.managed_labels.add(5, "同学群", "test")  # frozen ids are never managed
        body = {"username": "wxid_a", "add": ["微信助理测试"], "expectedLabels": []}
        self.assertEqual(self.call(server, "/v1/contacts/labels", body, idem=self.key())[0], 200)
        operation, sent, timeout = self.calls[-1]
        self.assertEqual((operation, timeout, sent["managedLabelIds"]), ("agentx_labels", 180, [13]))
        self.assertNotIn("allowExisting", sent)
        self.call(server, "/v1/contacts/labels", dict(body, allowExisting=True), idem=self.key())
        self.assertTrue(self.calls[-1][1]["allowExisting"])
        with self.assertRaises(ValueError):
            state.agentx_write("labels", dict(body, allowExisting=True), self.key(), direct=False)
        self.results.append({"username": "wxid_a", "verified": False, "dispatchAttempted": False,
                             "httpStatus": 403, "stage": "managed_label_guard"})
        status, payload, _ = self.call(server, "/v1/contacts/labels",
                                       {"username": "wxid_a", "add": ["家人"]}, idem=self.key())
        self.assertEqual((status, payload["status"]), (403, "rejected"))

    def test_label_create_registers_managed_id(self):
        server, state = self.serve()
        self.results.append({"name": "托管A", "labelId": 14, "created": True, "changed": True, "verified": True})
        status, payload, _ = self.call(server, "/v1/labels", {"name": "托管A", "viaUsername": "wxid_a"},
                                       idem=self.key())
        self.assertEqual((status, payload["managed"]), (200, True))
        self.assertEqual(state.managed_labels.ids(), [14])
        status, view, _ = self.call(server, "/v1/labels/managed", key=self.READ)
        self.assertEqual(view["ids"], [14])

    def test_not_in_session_list_is_404_and_paused_worker_is_423(self):
        server, _ = self.serve({"agentxAdmin": {"contactMinIntervalSeconds": 0}})
        self.results.append({"chatId": "wxid_a", "verified": False, "dispatchAttempted": False,
                             "notInSessionList": True, "stage": "notInSessionList"})
        status, payload, _ = self.call(server, "/v1/sessions/pin", {"chatId": "wxid_a", "pinned": True},
                                       idem=self.key())
        self.assertEqual((status, payload["status"]), (404, "rejected"))
        self.results.append(gateway.BridgeWorkerError(
            "SendOperationError: writes paused: x", details={"stage": "writes_paused", "dispatchAttempted": False}))
        status, payload, _ = self.call(server, "/v1/sessions/pin", {"chatId": "wxid_b", "pinned": True},
                                       idem=self.key())
        self.assertEqual(status, 423)

    def test_wave2_read_routes(self):
        server, state = self.serve()
        events = types.SimpleNamespace(
            read=mock.Mock(return_value={"data": [], "nextSeq": 7, "headSeq": 7}),
            state={"running": True}, status=lambda: {"running": True}, trigger=lambda: None)
        state.events = events
        status, page, _ = self.call(server, "/v1/events?afterSeq=3&wait=0", key=self.READ)
        self.assertEqual((status, page["nextSeq"]), (200, 7))
        events.read.side_effect = ValueError("afterSeq must be a non-negative integer event seq")
        self.assertEqual(self.call(server, "/v1/events?afterSeq=x", key=self.READ)[0], 400)
        self.assertEqual(self.call(server, "/v1/filehelper/commands?afterSeq=bad", key=self.READ)[0], 400)
        self.assertEqual(self.call(server, "/v1/groups/nicknames?chatId=wxid_a", key=self.READ)[0], 400)
        routes = [
            ("/v1/filehelper/commands?limit=5", "agentx_filehelper_commands"),
            ("/v1/unreplied?ext=1&maxDays=3", "agentx_unreplied_ext"),
            ("/v1/history?chatId=wxid_a&enrich=1&limit=5", "agentx_history_ext"),
            ("/v1/groups/nicknames?chatId=1@chatroom", "agentx_group_nicknames"),
            ("/v1/people?offset=0&limit=600", "agentx_people_page"),
            ("/v1/contacts/export?scope=friends", "agentx_contacts_export"),
            ("/v1/contacts/changes?afterSeq=0", "agentx_contacts_changes"),
            ("/v1/contacts/origins?limit=5", "agentx_contacts_origins"),
            ("/v1/contacts/origin?username=wxid_a", "agentx_contacts_origin"),
            ("/v1/contacts/wxid_a/origin", "agentx_contacts_origin"),
            ("/v1/contacts/remark/capabilities", "agentx_remark_caps"),
        ]
        for path, operation in routes:
            status, _, _ = self.call(server, path, key=self.READ)
            self.assertEqual((status, self.calls[-1][0]), (200, operation), path)
        self.assertEqual(self.calls[-2][1]["username"], "wxid_a")
        self.assertEqual(self.call(server, "/v1/people?q=a&limit=5", key=self.READ)[0], 200)
        self.assertEqual(self.calls[-1][0], "agentx_people")  # wave-1 view unchanged
        self.results.append(gateway.BridgeWorkerError("LookupError: unknown contact"))
        self.assertEqual(self.call(server, "/v1/contacts/wxid_zz/origin", key=self.READ)[0], 404)
        self.results.append(gateway.BridgeWorkerError("ValueError: bad snapshotId"))
        self.assertEqual(self.call(server, "/v1/contacts/diff?snapshotId=contacts-20261028T000000Z-0123456789ab",
                                   key=self.READ)[0], 400)
        self.assertEqual(self.call(server, "/v1/contacts/diff?snapshotId=nope", key=self.READ)[0], 400)
        # live remark capability probe touches the UI: full key only
        self.assertEqual(self.call(server, "/v1/contacts/remark/capabilities?live=1&username=wxid_a",
                                   key=self.READ)[0], 403)
        # search: no index in this home -> worker fallback (agentx_search)
        self.results.append({"data": [], "count": 0, "engine": "legacy-scan", "complete": False})
        status, result, _ = self.call(server, "/v1/search?q=abc", key=self.READ)
        self.assertEqual((status, self.calls[-1][0], result["gatewaySentExcluded"]), (200, "agentx_search", 0))
        self.call(server, "/v1/search?q=abc&forceLegacy=1", key=self.READ)
        self.assertEqual(self.calls[-1][0], "search")
        status, info, _ = self.call(server, "/v1/search/status", key=self.READ)
        self.assertEqual(status, 200)
        self.assertIn("indexer", info)
        for path in ("/v1/health", "/v1/quota", "/v1/admin/writes", "/v1/agent/heartbeat"):
            self.assertEqual(self.call(server, path, key=self.READ)[0], 200, path)
        status, _, _ = self.call(server, "/v1/agent/heartbeat", {"agent": "mac"}, key=self.READ)
        self.assertEqual(status, 200)
        status, snap, _ = self.call(server, "/v1/contacts/snapshot", {"trigger": "manual"})
        self.assertEqual((status, self.calls[-1][0]), (200, "agentx_contacts_snapshot"))
        self.assertEqual(self.call(server, "/v1/contacts/snapshot", {"trigger": "manual"}, key=self.READ)[0], 403)
        status, payload, _ = self.call(server, "/v1/admin/search/reindex", {})
        self.assertEqual((status, payload["rebuildRequested"]), (202, True))

    def test_search_hides_gateway_filehelper_pushes(self):
        server, state = self.serve()
        key = self.key("push")
        state.archive.begin_send(key, "filehelper", "待回3｜家人甲")
        result = {"data": [
            {"chatId": "filehelper", "fromSelf": True, "content": "待回3｜家人甲", "contentTruncated": False},
            {"chatId": "filehelper", "fromSelf": True, "content": "/找 家人甲", "contentTruncated": False},
            {"chatId": "wxid_a", "fromSelf": False, "content": "待回3｜家人甲"},
        ], "count": 3}
        filtered = state._exclude_gateway_sends(result)
        self.assertEqual(filtered["gatewaySentExcluded"], 1)
        self.assertEqual([i["content"] for i in filtered["data"]], ["/找 家人甲", "待回3｜家人甲"])

    def test_capabilities_and_status_list_wave2(self):
        _, state = self.serve()
        caps = state.capabilities("read")
        for name in ("events", "filehelperCommands", "unrepliedExt", "historyEnrich", "groupNicknames",
                     "peoplePaging", "contactsExport", "contactsChanges", "contactsOrigin", "searchIndex",
                     "health", "jobs", "quota", "remarkCapabilities"):
            self.assertIn(name, caps["read"], name)
        for name in ("labels", "phone", "labelCreate", "mute", "textAt", "writesKillSwitch", "userCommandOnly"):
            self.assertIn(name, caps["write"], name)
        self.assertIn("admin", caps)
        self.assertEqual(caps["write"]["userCommandOnly"]["confirmation"], "USER_COMMAND")
        status = state.status()
        for name in ("writesPaused", "events", "contactsWatcher", "search", "hookErrors"):
            self.assertIn(name, status)

    def test_admin_unavailable_fails_closed(self):
        server, state = self.serve()
        state.admin = None
        status, payload, _ = self.call(server, "/v1/sessions/pin", {"chatId": "wxid_a", "pinned": True},
                                       idem=self.key())
        self.assertEqual(status, 503)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.call(server, "/v1/health", key=self.READ)[0], 503)


class Wave2BridgeTests(unittest.TestCase):
    def test_execute_routes_every_wave2_operation(self):
        modules = {}

        def fake_module(name):
            if name not in modules:
                namespace = types.SimpleNamespace()
                namespace.BRIDGE_OPERATIONS = {op: (lambda op: lambda db, p: {"op": op})(op)
                                               for op in bridge.AGENTX_EVENTS_OPERATIONS}
                namespace.run = lambda db, op, p: {"op": op}
                for attr in ("db_probe", "send_readback", "index_step", "search", "status"):
                    setattr(namespace, attr, (lambda attr: lambda db, p: {"op": attr})(attr))
                modules[name] = namespace
            return modules[name]

        with mock.patch.object(bridge, "database", return_value=object()), \
                mock.patch.object(bridge, "_agentx_module", side_effect=fake_module):
            for op in bridge.AGENTX_CONTACTS_OPERATIONS:
                self.assertEqual(bridge.execute(op, {}), {"op": op})
            for op in bridge.AGENTX_EVENTS_OPERATIONS:
                self.assertEqual(bridge.execute(op, {}), {"op": op})
            for op, attr in {**bridge.AGENTX_ADMIN_OPERATIONS, **bridge.AGENTX_SEARCH_OPERATIONS}.items():
                self.assertEqual(bridge.execute(op, {}), {"op": attr})
        for op in ("agentx_labels", "agentx_create_label", "agentx_phone", "agentx_mute",
                   "agentx_send_at", "agentx_remark_caps"):
            self.assertIn(op, bridge.AGENTX_UI_OPERATIONS)

    def test_managed_label_guard(self):
        ui = types.SimpleNamespace(
            label_table=lambda db: {1: "家人", 12: "gc", 13: "微信助理测试", 14: "别人的新标签"},
            FROZEN_LABELS={i: "" for i in range(1, 13)})
        with mock.patch.object(bridge, "_agentx_module", return_value=ui):
            guard = lambda payload: bridge._managed_label_guard(None, dict(payload, username="wxid_a"))  # noqa: E731
            refused = guard({"add": ["家人"], "managedLabelIds": [13]})
            self.assertEqual((refused["httpStatus"], refused["stage"]), (403, "managed_label_guard"))
            self.assertTrue(refused["unmanagedLabels"][0]["frozen"])
            self.assertEqual(guard({"remove": ["别人的新标签"], "managedLabelIds": [13]})["httpStatus"], 403)
            self.assertIsNone(guard({"add": ["微信助理测试"], "managedLabelIds": [13]}))
            # fix 2026-10-28: allowExisting never reaches the 12 frozen labels
            frozen = guard({"add": ["家人"], "managedLabelIds": [13], "allowExisting": True})
            self.assertEqual((frozen["httpStatus"], frozen["frozen"]), (403, True))
            self.assertEqual(guard({"remove": ["gc"], "managedLabelIds": [13],
                                    "allowExisting": True})["httpStatus"], 403)
            self.assertIsNone(guard({"remove": ["别人的新标签"], "managedLabelIds": [13],
                                     "allowExisting": True}))
            self.assertEqual(guard({"add": ["没有"], "managedLabelIds": [13]})["httpStatus"], 422)

    def test_filehelper_resolves_to_function_section_item(self):
        target = bridge.resolve_send_target(None, "filehelper")
        self.assertTrue(target["functionItem"])

        class Node:
            def __init__(self, name, aid="", cls="mmui::XTableCell", children=()):
                self.Name, self.AutomationId, self.ClassName = name, aid, cls
                self._children = list(children)

            def GetChildren(self):
                return self._children

        def tree(*extra):
            return Node("list", children=[
                Node("功能"),
                Node("文件传输助手", "search_item_function_文件传输助手"),
                Node("聊天记录"),
                Node("文件传输助手", "", "mmui::SearchMessageCellView"),
                Node("搜索网络结果"),
                Node("文件传输助手"), *extra])

        driver = types.SimpleNamespace(_find_search_list=lambda timeout: tree())
        found = bridge._find_exact_search_item(driver, "文件传输助手", "文件传输助手", timeout=0.5,
                                               function_item=True)
        self.assertEqual(found.AutomationId, "search_item_function_文件传输助手")
        with self.assertRaises(RuntimeError):  # the old contact-only rule never matched it
            bridge._find_exact_search_item(driver, "文件传输助手", "文件传输助手", timeout=0.3)
        fake = Node("list", children=[Node("搜索网络结果"),
                                      Node("文件传输助手", "search_item_function_文件传输助手")])
        driver = types.SimpleNamespace(_find_search_list=lambda timeout: fake)
        with self.assertRaises(RuntimeError):  # outside 功能: never clicked
            bridge._find_exact_search_item(driver, "文件传输助手", "文件传输助手", timeout=0.3,
                                           function_item=True)

    def test_unknown_receiver_is_validation_not_indeterminate(self):
        with mock.patch.object(bridge, "resolve_send_target", side_effect=ValueError("not present")), \
                mock.patch.object(bridge, "database", return_value=object()):
            text = "x"
            with self.assertRaises(bridge.SendOperationError) as caught:
                bridge.execute("send_text", {"receiver": "wxid_nobody", "text": text,
                                             "textSha256": sha(text)})
        self.assertEqual((caught.exception.stage, caught.exception.dispatch_attempted),
                         ("validation", False))

    def test_probe_is_lock_free(self):
        self.assertIn("probe", bridge.LOCK_FREE_OPERATIONS)

    def test_kill_switch_flag_blocks_ui_writes_but_not_filehelper_sends(self):
        flag = bridge.RUNTIME_HOME / "state" / "WRITES_PAUSED"
        flag.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(lambda: flag.unlink() if flag.exists() else None)
        self.assertIsNone(bridge._writes_block_reason("pin", "wxid_a"))
        flag.write_text(json.dumps({"paused": True, "reason": "test"}), encoding="utf-8")
        self.assertIn("test", bridge._writes_block_reason("pin", "wxid_a"))
        self.assertIsNone(bridge._writes_block_reason("send", "filehelper"))
        self.assertIsNotNone(bridge._writes_block_reason("send", "wxid_a"))
        with self.assertRaises(bridge.SendOperationError) as caught:
            bridge.agentx_ui_write(None, "agentx_mute", {"chatId": "1@chatroom", "muted": True})
        self.assertEqual((caught.exception.stage, caught.exception.dispatch_attempted), ("writes_paused", False))
        with mock.patch.object(bridge, "database", return_value=object()), \
                mock.patch.object(bridge, "background_create_group") as create, \
                self.assertRaises(bridge.SendOperationError) as caught:
            bridge.execute("create_group", {"members": [{"username": "wxid_a"}]})
        self.assertEqual((caught.exception.stage, caught.exception.dispatch_attempted), ("writes_paused", False))
        create.assert_not_called()

    def test_result_line_escapes_unicode_line_separators(self):
        out = io.StringIO()
        with mock.patch.object(bridge, "execute", return_value={"remark": "a b\x85c "}), \
                mock.patch.object(sys, "argv", ["bridge_worker.py", "agentx_people"]), \
                mock.patch.object(sys, "stdin", io.StringIO("{}")), contextlib.redirect_stdout(out):
            bridge.main()
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        result = json.loads(lines[0][len(bridge.RESULT_PREFIX):])
        self.assertEqual(result["data"]["remark"], "a b\x85c ")


if __name__ == "__main__":
    unittest.main()
