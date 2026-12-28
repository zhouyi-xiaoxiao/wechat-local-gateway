"""The README's safety claims, checked against the real gateway wiring.

    only this computer can connect          LoopbackOnlyTests
    writes on unless you turn them off     WritesOnByDefaultTests
    allowLegacyUiWrites stops every write   MasterSwitchTests
    writes need the account you named       OwnerAccountTests
    the read-only key cannot write          ReadOnlyKeyTests
    daily limits                            DailyLimitTests
    one call pauses every write             PauseTests
    queued writes pass the same checks      JobQueueTests

A fake worker stands in for the Weixin UI, so nothing is sent.  Each "refused"
test has a counterpart where the same request gets through: a request that was
only refused because its body is wrong would fail there.
"""
import base64
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from unittest import mock

_LIVE_HOME = pathlib.Path(__file__).resolve().parents[2]
if not os.environ.get("WECHAT_GATEWAY_HOME"):
    os.environ["WECHAT_GATEWAY_HOME"] = tempfile.mkdtemp(prefix="safety-test-home-")
if pathlib.Path(os.environ["WECHAT_GATEWAY_HOME"]).resolve() == _LIVE_HOME:
    raise RuntimeError("refusing to run tests with WECHAT_GATEWAY_HOME set to the live gateway home")

APP = pathlib.Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

try:
    import psutil  # noqa: F401
    SPEC = importlib.util.spec_from_file_location("gateway_safety", APP / "gateway.py")
    gateway = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(gateway)
except ImportError:  # pragma: no cover - psutil only on the gateway host
    gateway = None

import agentx_admin  # noqa: E402

OWNER = "wxid_owner0000001"
FULL_KEY, READ_KEY = "f" * 40, "r" * 40
EXAMPLE_CONFIG = _LIVE_HOME / "config.example.json"
LIMITS = ("sendDailyLimit", "contactDailyLimit", "pinDailyLimit")
GROUP, CARD_CHAT, MEMBER = "90000000001@chatroom", "wxid_cardchat0001", "wxid_member000001"
COMMAND = {"confirmation": "USER_COMMAND", "userCommandSeq": "s:1:0:1"}

# Every route that changes something in Weixin: a valid body, and the worker
# operation that drives the UI for it.
WRITES = {
    "/v1/messages/text": (
        {"receiver": "wxid_a", "text": "hi", "textSha256": hashlib.sha256(b"hi").hexdigest()}, "send_text"),
    "/v1/messages/file": (
        {"receiver": "wxid_a", "fileName": "note.txt",
         "contentBase64": base64.b64encode(b"hi").decode("ascii"),
         "fileSha256": hashlib.sha256(b"hi").hexdigest()}, "send_file"),
    "/v1/messages/image": (
        {"receiver": "wxid_a", "fileName": "shot.png",
         "contentBase64": base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii"),
         "fileSha256": hashlib.sha256(b"\x89PNG\r\n\x1a\n").hexdigest()}, "send_file"),
    "/v1/messages/text-at": (
        {"groupId": GROUP, "text": "hi", "atUsernames": ["wxid_a"], "confirmation": "USER_COMMAND"},
        "agentx_send_at"),
    "/v1/groups": (
        {"members": [{"username": "wxid_a", "query": "a", "expectedName": "A"}], "confirmation": "EXECUTE"},
        "create_group"),
    "/v1/sessions/pin": ({"chatId": "wxid_a", "pinned": True}, "agentx_pin"),
    "/v1/sessions/mute": ({"chatId": GROUP, "muted": True, **COMMAND}, "agentx_mute"),
    "/v1/contacts/remark": ({"username": "wxid_a", "remark": "x"}, "agentx_remark"),
    "/v1/contacts/labels": ({"username": "wxid_a", "add": ["示例标签"]}, "agentx_labels"),
    "/v1/contacts/phone": ({"username": "wxid_a", "phones": ["12345678901"]}, "agentx_phone"),
    "/v1/labels": ({"name": "示例标签", "viaUsername": "wxid_a"}, "agentx_create_label"),
    "/v1/contacts/friend-requests": (
        {"source": {"kind": "card", "chatId": CARD_CHAT, "localId": 8}, "expectedNickname": "示例联系人",
         "verifyText": "我是示例用户", "mode": "preflight"}, "social_preflight"),
    "/v1/groups/invite": (
        {"groupId": GROUP, "expectedGroupName": "示例群", "mode": "preflight",
         "members": [{"username": MEMBER, "expectedName": "示例成员"}]}, "social_preflight"),
}
# The job queue runs its own list of write kinds.
QUEUED = {
    "send": {"receiver": "wxid_a", "text": "hi"},
    "pin": {"chatId": "wxid_a", "pinned": True},
    "remark": {"username": "wxid_a", "remark": "x"},
    "labels": {"username": "wxid_a", "add": ["示例标签"]},
    "phone": {"username": "wxid_a", "phones": ["12345678901"]},
    "labelCreate": {"name": "示例标签", "viaUsername": "wxid_a"},
}
# Not Weixin writes, but they change the gateway's own state: full key only.
FULL_KEY_ONLY = {
    "/v1/admin/writes": {"paused": False},
    "/v1/jobs": {"kind": "pin", "chatId": "wxid_a", "pinned": True},
    "/v1/jobs/control": {"action": "pause"},
    "/v1/contacts/snapshot": {},
    "/v1/admin/search/reindex": {},
}


def new_key():
    return f"safety-{uuid.uuid4().hex}"


@unittest.skipIf(gateway is None, "psutil/gateway not importable here")
class SafetyCase(unittest.TestCase):
    """A gateway in its own empty home; ``self.ops`` lists what the worker was asked to do."""

    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp(prefix="gateway-safety-")).resolve()
        self.addCleanup(shutil.rmtree, self.home, True)
        state = self.home / "state"
        state.mkdir()
        paths = mock.patch.multiple(
            gateway, RUNTIME_HOME=self.home, CONFIG_PATH=self.home / "config.json",
            API_KEY_PATH=self.home / "api-key.txt", READ_API_KEY_PATH=self.home / "read-api-key.txt",
            ARCHIVE_PATH=state / "wechat-archive.sqlite3", WEIXIN_BUILD_PATH=state / "weixin-build.json",
            MANAGED_LABELS_PATH=state / "agentx-managed-labels.json", SELFTEST_PATH=state / "selftest.json")
        paths.start()
        self.addCleanup(paths.stop)
        self.ops = []

    def run_worker(self, operation, payload=None, timeout=90, **_):
        self.ops.append(operation)
        if operation == "agentx_command_check":
            return {"ok": True, "seq": payload["seq"]}
        if operation == "social_preflight":
            return {"status": "preflight_ok", "dispatchAttempted": False}
        if operation == "send_text":
            return {"verified": True, "inputSha256": payload["textSha256"]}
        return {"verified": True, "changed": True}

    def state(self, config):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211, **config})
        state.phase, state.account = "connected", OWNER
        state._run_worker = self.run_worker
        if state.admin is not None:
            self.addCleanup(state.admin.stop)
        return state

    def serve(self, config):
        self.app = self.state(config)
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        self.server.app, self.server.api_key, self.server.read_api_key = self.app, FULL_KEY, READ_KEY
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, path, body=None, api_key=FULL_KEY, **more_headers):
        """(HTTP status, JSON, headers, worker operations this request caused)"""
        headers = {"Content-Type": "application/json", "Idempotency-Key": new_key(), **more_headers}
        if api_key:
            headers["Authorization"] = "Bearer " + api_key
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}", headers=headers,
            data=None if body is None else json.dumps(body).encode("utf-8"))
        before = len(self.ops)
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                status, payload, headers = response.status, json.load(response), response.headers
        except urllib.error.HTTPError as error:
            with error:
                status, payload, headers = error.code, json.load(error), error.headers
        return status, payload, headers, self.ops[before:]

    def allow_social(self):
        """Everything friend requests and group invites need besides the master switch."""
        for name, data in {
            "social-limits.json": {
                "friendAddEnabled": True, "groupInviteEnabled": True, "preflightMinIntervalSeconds": 0,
                "friendAddAllowedNicknames": ["示例联系人"], "friendAddAllowedSources": [f"{CARD_CHAT}:8"],
                "groupInviteAllowedGroups": [GROUP], "groupInviteAllowedMembers": [MEMBER]},
            "weixin-build.json": {"build": "4.2.0.13", "live": True},
            "social-picker-baseline.json": {
                "schema": 1, "weixinBuild": "4.2.0.13", "reachedPicker": True, "toggleCount": 1,
                "shareHistoryOk": True, "toggles": [{"type": "CheckBoxControl", "class": "mmui::XCheckBox",
                                                     "aid": "share_history_cb", "name": "分享聊天记录",
                                                     "checked": False}]},
        }.items():
            (self.home / "state" / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def load(self, config):
        """load_or_create_config() with this config.json (None: first start, no file)."""
        gateway.CONFIG_PATH.unlink(missing_ok=True)
        if config is not None:
            text = config if isinstance(config, str) else json.dumps(config)
            gateway.CONFIG_PATH.write_text(text, encoding="utf-8")
        return gateway.load_or_create_config()[0]


class LoopbackOnlyTests(SafetyCase):
    def test_any_other_bind_address_is_refused(self):
        for bind in ("0.0.0.0", "::", "::1", "localhost", "192.0.2.10", "", None):
            with self.subTest(bind=bind), self.assertRaisesRegex(ValueError, "127.0.0.1"):
                self.load({"bind": bind, "port": 3211})
        with self.assertRaisesRegex(ValueError, "127.0.0.1"):
            self.load({"port": 3211})

    def test_the_server_listens_on_the_checked_address(self):
        self.load(None)
        with mock.patch.object(gateway, "GatewayState"), \
                mock.patch.object(gateway, "ThreadingHTTPServer") as server:
            gateway.main()
        self.assertEqual(server.call_args.args[0], ("127.0.0.1", 3211))


class WritesOnByDefaultTests(SafetyCase):
    def test_first_start_without_a_config_allows_writes(self):
        self.assertTrue(self.state(self.load(None)).allow_legacy_ui_writes)
        # and so is the config.json that the first start leaves behind
        written = json.loads(gateway.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertTrue(self.state(written).allow_legacy_ui_writes)

    def test_the_example_config_allows_writes(self):
        config = self.load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
        self.assertIs(config["allowLegacyUiWrites"], True)
        self.assertTrue(self.state(config).allow_legacy_ui_writes)

    def test_json_false_turns_writes_off(self):
        config = self.load({"bind": "127.0.0.1", "port": 3211, "allowLegacyUiWrites": False})
        self.assertFalse(self.state(config).allow_legacy_ui_writes)

    def test_only_json_booleans_are_accepted(self):
        for value in ("false", "true", "0", "", 0, 1, None, [True]):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "allowLegacyUiWrites"):
                    self.load({"bind": "127.0.0.1", "port": 3211, "allowLegacyUiWrites": value})
                self.assertFalse(self.state({"allowLegacyUiWrites": value}).allow_legacy_ui_writes)
        config = self.load({"bind": "127.0.0.1", "port": 3211, "allowLegacyUiWrites": True})
        self.assertTrue(self.state(config).allow_legacy_ui_writes)


class MasterSwitchTests(SafetyCase):
    LIMITS_OFF = {"agentxAdmin": {"contactMinIntervalSeconds": 0}}

    def test_the_lists_above_cover_every_write(self):
        self.assertEqual(set(WRITES), set(gateway.GATED_WRITE_PATHS))
        self.assertEqual(set(WRITES), set(agentx_admin.WRITE_PATHS) | set(gateway.AGENTX_WRITE_PATHS))
        self.assertEqual(set(QUEUED), set(agentx_admin.QUEUEABLE_KINDS))

    def test_switch_off_refuses_every_write_route(self):
        self.allow_social()
        self.serve({"allowLegacyUiWrites": False, **self.LIMITS_OFF})
        for path, (body, _) in WRITES.items():
            with self.subTest(path=path):
                status, payload, _, ops = self.call(path, body)
                self.assertEqual((status, payload["status"]), (503, "failed_retryable"))
                # mute first looks its user command up in the local database
                self.assertEqual(ops, ["agentx_command_check"] if path == "/v1/sessions/mute" else [])

    def test_switch_off_fails_an_accepted_async_send_for_good(self):
        """``Prefer: respond-async`` answers 202 first; the send then fails and is not kept for later."""
        self.serve({"allowLegacyUiWrites": False})
        body, key = WRITES["/v1/messages/text"][0], new_key()
        status, answer, _, _ = self.call("/v1/messages/text", body,
                                         **{"Idempotency-Key": key, "Prefer": "respond-async"})
        self.assertEqual(status, 202, answer)
        deadline = time.monotonic() + 60
        while self.app.archive.get_send(key)["status"] == "pending" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.app.archive.get_send(key)["status"], "failed_retryable")
        self.assertEqual(self.ops, [])

    def test_switch_on_lets_the_same_requests_through(self):
        self.allow_social()
        self.serve({"allowLegacyUiWrites": True, **self.LIMITS_OFF})
        for path, (body, operation) in WRITES.items():
            with self.subTest(path=path):
                status, payload, _, ops = self.call(path, body)
                self.assertEqual(status, 200, payload)
                self.assertIn(operation, ops)

    def test_switch_applies_to_queued_writes(self):
        off, on = self.state({"allowLegacyUiWrites": False, **self.LIMITS_OFF}), self.state(self.LIMITS_OFF)
        for kind, payload in QUEUED.items():
            with self.subTest(kind=kind):
                status, result = off.admin.executors[kind](dict(payload), new_key())
                self.assertEqual((status, result["status"], self.ops), (503, "failed_retryable", []))
                self.assertEqual(on.admin.executors[kind](dict(payload), new_key())[0], 200)
                self.assertEqual(len(self.ops), 1)
                self.ops.clear()

    def test_switch_applies_to_the_live_remark_probe(self):
        # live=1 opens a contact's remark dialog, types and cancels
        path = "/v1/contacts/remark/capabilities?live=1&username=wxid_a"
        self.serve({"allowLegacyUiWrites": False})
        self.assertEqual(self.call(path)[0], 503)
        self.assertEqual(self.ops, [])
        self.app.allow_legacy_ui_writes = True
        self.assertEqual(self.call(path)[0], 200)
        self.assertEqual(self.ops, ["agentx_remark_caps"])

    def test_capabilities_say_so(self):
        flags = ("text", "groups", "pin", "remark", "labels", "phone", "labelCreate", "mute", "textAt", "jobs")
        self.serve({"allowLegacyUiWrites": False})
        payload = self.call("/v1/capabilities")[1]
        self.assertEqual({name: payload["write"][name] for name in flags}, dict.fromkeys(flags, False))
        self.assertFalse(payload["api"]["write"] or payload["api"]["callerCanWrite"])
        self.app.allow_legacy_ui_writes = True
        payload = self.call("/v1/capabilities")[1]
        self.assertEqual({name: payload["write"][name] for name in flags}, dict.fromkeys(flags, True))


class OwnerAccountTests(SafetyCase):
    def test_writes_need_the_logged_in_account_to_be_the_configured_one(self):
        self.allow_social()
        # ownerWxid left empty: the account logged in on this PC is the owner
        for owner, allowed in (("", True), ("wxid_somebody_else", False), ("wxid_myself", True)):
            self.serve({"allowLegacyUiWrites": True, "ownerWxid": owner,
                        "agentxAdmin": {"contactMinIntervalSeconds": 0}})
            self.app.account = "wxid_myself"
            for path, (body, operation) in WRITES.items():
                with self.subTest(ownerWxid=owner, path=path):
                    if "userCommandSeq" in body:
                        # a user command works once; each owner case brings its own
                        body = {**body, "userCommandSeq": f"s:1:0:{len(owner) + 1}"}
                    status, payload, _, ops = self.call(path, body)
                    self.assertEqual(status, 200 if allowed else 423, payload)
                    self.assertEqual(operation in ops, allowed)
                    self.assertEqual(bool(ops), allowed)


class ReadOnlyKeyTests(SafetyCase):
    def test_only_the_full_key_can_write(self):
        self.serve({"allowLegacyUiWrites": True})
        routes = {path: body for path, (body, _) in WRITES.items()}
        routes.update({alias: routes[path] for alias, path in gateway.WRITE_PATH_ALIASES.items()})
        for path, body in {**routes, **FULL_KEY_ONLY}.items():
            with self.subTest(path=path):
                self.assertEqual(self.call(path, body, api_key=READ_KEY)[0], 403)
                self.assertEqual(self.call(path, body, api_key=None)[0], 401)
                self.assertEqual(self.call(path, body, api_key="x" * 40)[0], 401)
        self.assertEqual(self.call("/v1/contacts/remark/capabilities?live=1&username=wxid_a",
                                   api_key=READ_KEY)[0], 403)
        self.assertEqual(self.ops, [])
        # the same key does read
        self.assertEqual(self.call("/v1/capabilities", api_key=READ_KEY)[0], 200)


class DailyLimitTests(SafetyCase):
    def test_the_example_config_does_not_raise_the_built_in_limits(self):
        built_in = {name: agentx_admin.DEFAULTS[name] for name in LIMITS}
        self.assertEqual(built_in, {"sendDailyLimit": 20, "contactDailyLimit": 200, "pinDailyLimit": 120})
        example = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))["agentxAdmin"]
        for name in LIMITS:
            self.assertLessEqual(example.get(name, built_in[name]), built_in[name], name)

    def test_each_limit_stops_the_next_write_over_http(self):
        self.serve({"allowLegacyUiWrites": True, "agentxAdmin": {
            "sendDailyLimit": 2, "contactDailyLimit": 2, "pinDailyLimit": 2, "contactMinIntervalSeconds": 0}})
        for path in ("/v1/messages/text", "/v1/contacts/remark", "/v1/sessions/pin"):
            body, operation = WRITES[path]
            with self.subTest(path=path):
                for _ in range(2):
                    status, payload, _, ops = self.call(path, body)
                    self.assertEqual((status, ops), (200, [operation]), payload)
                status, payload, headers, ops = self.call(path, body)
                self.assertEqual((status, payload["blockedBy"], ops), (429, "rateLimit", []))
                self.assertGreater(int(headers["Retry-After"]), 0)
        # messages to your own File Transfer Assistant are not counted
        self.assertEqual(self.call("/v1/messages/text", {**WRITES["/v1/messages/text"][0],
                                                         "receiver": "filehelper"})[0], 200)

    def test_a_limit_cannot_be_switched_off(self):
        for name in LIMITS:
            for value in (0, -1, "none", None):
                with self.subTest(limit=name, value=value):
                    with self.assertRaises((TypeError, ValueError)):
                        agentx_admin.AdminService._settings({"agentxAdmin": {name: value}})
        # the gateway still starts, but refuses every write
        with self.assertLogs(gateway.LOG, "ERROR"):
            self.serve({"allowLegacyUiWrites": True, "agentxAdmin": {"sendDailyLimit": 0}})
        for path, (body, _) in WRITES.items():
            with self.subTest(path=path):
                self.assertEqual(self.call(path, body)[0], 503)
        self.assertEqual(self.ops, [])


class PauseTests(SafetyCase):
    def test_pause_stops_every_write_route_until_you_resume(self):
        self.allow_social()
        self.serve({"allowLegacyUiWrites": True, "agentxAdmin": {"contactMinIntervalSeconds": 0}})
        self.assertEqual(self.call("/v1/admin/writes", {"paused": True, "reason": "test"})[0], 200)
        for path, (body, _) in WRITES.items():
            with self.subTest(path=path):
                status, payload, _, ops = self.call(path, body)
                self.assertEqual((status, payload["blockedBy"], ops), (423, "writesPaused", []))
        # messages to your own File Transfer Assistant still go out
        self.assertEqual(self.call("/v1/messages/text", {**WRITES["/v1/messages/text"][0],
                                                         "receiver": "filehelper"})[0], 200)
        self.assertEqual(self.call("/v1/admin/writes", {"paused": False})[0], 200)
        body, operation = WRITES["/v1/contacts/remark"]
        status, payload, _, ops = self.call("/v1/contacts/remark", body)
        self.assertEqual((status, ops), (200, [operation]), payload)


class JobQueueTests(SafetyCase):
    """POST /v1/jobs over HTTP.  Each serve() is a restart: the queue is on disk and stays."""
    ON = {"allowLegacyUiWrites": True, "agentxAdmin": {"contactMinIntervalSeconds": 0}}
    OFF = {**ON, "allowLegacyUiWrites": False}
    ALL = {"jobs": [{"kind": kind, "payload": payload} for kind, payload in QUEUED.items()]}

    def run_queue(self):
        """Give the queue runner more turns than there are jobs; what the worker was asked to do."""
        before = len(self.ops)
        for _ in range(len(QUEUED) + 2):
            self.app.admin.run_pending_once()
        return self.ops[before:]

    def queue(self):
        return [job["status"] for job in self.call("/v1/jobs")[1]["data"]]

    def test_switch_off_refuses_jobs_and_keeps_none_for_later(self):
        self.serve(self.OFF)
        for kind, payload in QUEUED.items():
            for body in ({"kind": kind, **payload}, {"jobs": [{"kind": kind, "payload": payload}]}):
                with self.subTest(kind=kind, body=body):
                    status, answer, _, _ = self.call("/v1/jobs", body)
                    self.assertEqual((status, answer["status"]), (503, "failed_retryable"))
        self.assertEqual(self.queue(), [])
        self.serve(self.ON)
        self.assertEqual(self.run_queue(), [])
        # the same jobs do run when they are sent with the switch on
        self.assertEqual(self.call("/v1/jobs", self.ALL)[0], 202)
        self.assertEqual(len(self.run_queue()), len(QUEUED))
        self.assertEqual(self.queue(), ["done"] * len(QUEUED))

    def test_jobs_from_before_the_switch_went_off_wait_and_can_be_cancelled(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                job = {"jobs": [{"kind": "send", "idempotencyKey": new_key(),
                                 "payload": {"receiver": "wxid_a", "text": "hi"}}]}
                self.serve(self.ON)
                self.assertEqual(self.call("/v1/jobs", job)[0], 202)
                self.serve(self.OFF)
                # a job that was tried and failed comes up again after a few seconds: look well past that
                for later in (0, 60, 120, 180):
                    self.app.admin.clock = lambda later=later: time.time() + later
                    self.assertEqual(self.run_queue(), [])
                    waiting = self.call("/v1/jobs")[1]["data"][-1]
                    self.assertEqual((waiting["status"], waiting["attempts"]), ("queued", 0))
                # refused again under the same key, the answer says the first one is still there
                status, answer, _, _ = self.call("/v1/jobs", job)
                self.assertEqual(status, 503)
                self.assertIn("jobs queued earlier are kept", answer["error"])
                if cancel:
                    self.assertEqual(self.call("/v1/jobs/control", {"action": "cancel"})[1]["affected"], 1)
                self.serve(self.ON)
                self.assertEqual(self.run_queue(), [] if cancel else ["send_text"])
                self.assertEqual(self.queue()[-1], "cancelled" if cancel else "done")

    def test_paused_jobs_wait_until_you_resume(self):
        self.serve(self.ON)
        self.call("/v1/admin/writes", {"paused": True})
        self.assertEqual(self.call("/v1/jobs", self.ALL)[0], 202)
        self.assertEqual(self.run_queue(), [])
        self.assertEqual(self.queue(), ["queued"] * len(QUEUED))
        # a message to your own File Transfer Assistant does not wait, as when sent directly
        self.call("/v1/jobs", {"kind": "send", "receiver": "filehelper", "text": "note"})
        self.assertEqual(self.run_queue(), ["send_text"])
        self.assertEqual(self.queue(), ["queued"] * len(QUEUED) + ["done"])
        self.call("/v1/admin/writes", {"paused": False})
        self.assertEqual(len(self.run_queue()), len(QUEUED))

    def test_jobs_wait_while_another_account_is_logged_in(self):
        self.serve({**self.ON, "ownerWxid": "wxid_myself"})
        self.app.account = "wxid_somebody_else"
        self.assertEqual(self.call("/v1/jobs", self.ALL)[0], 202)
        self.assertEqual(self.run_queue(), [])
        self.assertEqual(self.queue(), ["queued"] * len(QUEUED))
        self.app.account = "wxid_myself"
        self.assertEqual(len(self.run_queue()), len(QUEUED))

    def test_jobs_over_a_daily_limit_are_dropped(self):
        self.serve({**self.ON, "agentxAdmin": {
            "sendDailyLimit": 1, "contactDailyLimit": 1, "pinDailyLimit": 1, "contactMinIntervalSeconds": 0}})
        for kind in ("send", "remark", "pin"):
            with self.subTest(kind=kind):
                self.call("/v1/jobs", {"jobs": [
                    {"kind": kind, "payload": QUEUED[kind], "idempotencyKey": new_key()} for _ in range(2)]})
                self.assertEqual(len(self.run_queue()), 1)
                self.assertEqual(self.queue()[-2:], ["done", "rejected"])


if __name__ == "__main__":
    unittest.main()
