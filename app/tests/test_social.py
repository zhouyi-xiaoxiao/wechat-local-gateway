"""Tests for agentx_social / agentx_social_ui (friend request from a card, group invite).

Pure logic with fakes: no Weixin UI, no live profile.  Run in a staging copy;
WECHAT_GATEWAY_HOME defaults to a temp directory and the live home is refused.
"""
import importlib.util
import json
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timezone
from unittest import mock

_LIVE_HOME = pathlib.Path(__file__).resolve().parents[2]
if not os.environ.get("WECHAT_GATEWAY_HOME"):
    os.environ["WECHAT_GATEWAY_HOME"] = tempfile.mkdtemp(prefix="social-test-home-")
if pathlib.Path(os.environ["WECHAT_GATEWAY_HOME"]).resolve() == _LIVE_HOME:
    raise RuntimeError("refusing to run tests with WECHAT_GATEWAY_HOME set to the live gateway home")

ROOT = pathlib.Path(__file__).resolve().parent
APP = ROOT.parent
WORK = APP.parent / "work"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import agentx_admin  # noqa: E402
import agentx_social as social  # noqa: E402
import agentx_social_ui as sui  # noqa: E402
import agentx_ui  # noqa: E402

OWNER = "wxid_owner0000001"
T0 = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc).timestamp()
SEQ1 = "s:1796300000000:0:101"
SEQ2 = "s:1796300000500:0:102"
STUDY_GROUP = "90000000001@chatroom"
BOT = "wxid_botbotbot1234"
KEY = "fa-execute-" + "a" * 24
KEY2 = "fa-execute-" + "b" * 24


class Clock:
    def __init__(self, start=T0):
        self.t = float(start)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class FakeApp:
    def __init__(self):
        self.config = {}
        self.phase = "connected"
        self.account = OWNER
        self.allow_legacy_ui_writes = True


class WorkerError(Exception):
    def __init__(self, message, details):
        super().__init__(message)
        self.details = details


class FakeWorker:
    """Records calls; ``script[op]`` is a result dict, an exception or a callable."""

    def __init__(self):
        self.calls = []
        self.script = {}

    def __call__(self, op, payload, *, timeout, priority, lock_wait):
        self.calls.append({"op": op, "payload": payload, "timeout": timeout, "priority": priority,
                           "lockWait": lock_wait})
        value = self.script.get(op)
        if callable(value) and not isinstance(value, Exception):
            value = value(op, payload)
        if isinstance(value, Exception):
            raise value
        return value if value is not None else {}

    def ops(self):
        return [c["op"] for c in self.calls]


def friend_body(mode="execute", **over):
    body = {"source": {"kind": "card", "chatId": "samplecat", "localId": 8}, "expectedNickname": "示例服务号",
            "verifyText": "我是示例用户", "mode": mode}
    if mode == "execute":
        body.update(confirmation="USER_COMMAND", userCommandSeq=SEQ1)
    body.update(over)
    return body


def invite_body(mode="execute", **over):
    body = {"groupId": STUDY_GROUP, "expectedGroupName": "示例学习群",
            "members": [{"username": "samplecat", "expectedName": "王六"},
                        {"username": BOT, "expectedName": "示例服务号"}], "mode": mode}
    if mode == "execute":
        body.update(confirmation="USER_COMMAND", userCommandSeq=SEQ1,
                    watchAck={"ignoresMembers": ["samplecat", BOT]})
    body.update(over)
    return body


BASE_TOGGLE = {"type": "CheckBoxControl", "class": "mmui::XCheckBox", "aid": "share_history_cb",
               "name": "分享聊天记录", "checked": False}


def write_build(home, build="4.2.0.13", live=True):
    (home / "state").mkdir(parents=True, exist_ok=True)
    (home / "state" / "weixin-build.json").write_text(json.dumps({"build": build, "live": live}), encoding="utf-8")


def write_baseline(home, build="4.2.0.13", toggles=(BASE_TOGGLE,), **over):
    data = {"schema": 1, "weixinBuild": build, "reachedPicker": True, "toggles": [dict(t) for t in toggles],
            "toggleCount": len(toggles), "shareHistoryOk": True, "ownerConfirmedNoHiddenOption": False}
    data.update(over)
    (home / "state").mkdir(parents=True, exist_ok=True)
    (home / "state" / "social-picker-baseline.json").write_text(json.dumps(data, ensure_ascii=False),
                                                                 encoding="utf-8")
    return data


class ServiceCase(unittest.TestCase):
    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp(prefix="social-home-"))
        self.clock = Clock()
        self.app = FakeApp()
        self.admin = agentx_admin.AdminService(self.app, home=self.home, config={}, clock=self.clock)
        self.worker = FakeWorker()
        self.svc = social.SocialService(self.home, self.worker, self.admin, clock=self.clock)
        write_build(self.home)
        write_baseline(self.home)

    def limits(self, **over):
        data = {"friendAddEnabled": True, "friendAddAllowedNicknames": ["示例服务号"],
                "friendAddAllowedSources": ["samplecat:8"],
                "groupInviteEnabled": True, "groupInviteAllowedGroups": [STUDY_GROUP],
                "groupInviteAllowedMembers": ["samplecat", BOT]}
        data.update(over)
        path = self.home / "state" / "social-limits.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000 * (1 + int(time.time() * 1000) % 1000)))
        return data

    def post_friend(self, mode="execute", key=KEY, **over):
        return self.svc.handle_post(social.FRIEND_PATH, friend_body(mode, **over), key)

    def post_invite(self, mode="execute", key="gi-execute-" + "c" * 24, **over):
        return self.svc.handle_post(social.INVITE_PATH, invite_body(mode, **over), key)


# ======================================================================= budget
class TestBudget(unittest.TestCase):
    def test_every_request_stays_below_proxy_and_stale_threshold(self):
        for mode in social.MODES:
            self.assertLess(social.request_budget_seconds(mode), social.PROXY_TIMEOUT_S, mode)
            self.assertLess(social.request_budget_seconds(mode), social.IN_PROGRESS_STALE_S, mode)
        # lock wait + worker + cleanup lock + cleanup + overhead
        self.assertEqual(social.request_budget_seconds("execute"), 15 + 135 + 10 + 25 + 10)
        # the worker stops starting UI steps early enough for its finally-cleanup (>= 20 s)
        for mode in ("preflight", "execute"):
            self.assertGreaterEqual(social.WORKER_TIMEOUT_S[mode] - social.worker_step_budget_seconds(mode), 20)
        # and the readback GET (read lock + worker) stays under the 95 s non-slow proxy timeout
        self.assertLess(social.READ_LOCK_WAIT_S + social.WORKER_TIMEOUT_S["readback"], 95)

    @unittest.skipUnless((WORK / "mac_write_proxy.py").exists(), "optional remote write proxy is not part of this repository")
    def test_proxies_route_the_social_paths(self):
        text = (WORK / "mac_write_proxy.py").read_text(encoding="utf-8")
        self.assertIn("timeout=200 if path in SLOW_PATHS", text)
        namespace = {}
        for name in ("READ_PATHS", "WRITE_PATHS", "SLOW_PATHS"):
            match = re.search(r"^" + name + r" = (\{.*?\})\n", text, re.S | re.M)
            namespace[name] = eval(match.group(1))  # noqa: S307 - literal sets from our own file
        for path in social.SOCIAL_PATHS:
            self.assertIn(path, namespace["WRITE_PATHS"])
            self.assertIn(path, namespace["SLOW_PATHS"])
            self.assertIn(path, namespace["READ_PATHS"])
        read = (WORK / "mac_read_proxy.py").read_text(encoding="utf-8")
        allowed = eval(re.search(r"^ALLOWED = (\{.*?\})\n", read, re.S | re.M).group(1))  # noqa: S307
        for path in social.SOCIAL_PATHS:
            self.assertIn(path, allowed)

    def test_worker_deadline_counts_time_since_process_start(self):
        fake_psutil = types.SimpleNamespace(Process=lambda: types.SimpleNamespace(create_time=lambda: time.time() - 20))
        with mock.patch.dict(sys.modules, {"psutil": fake_psutil}):
            left = sui.worker_deadline({"stepBudgetSeconds": 95}) - time.monotonic()
        self.assertLess(left, 76)
        self.assertGreater(left, 70)


# ======================================================================= config
class TestConfig(ServiceCase):
    def test_defaults_are_off_and_empty(self):
        self.assertFalse(social.DEFAULT_LIMITS["friendAddEnabled"])
        self.assertFalse(social.DEFAULT_LIMITS["groupInviteEnabled"])
        for key in ("friendAddAllowedNicknames", "friendAddAllowedSources", "groupInviteAllowedGroups",
                    "groupInviteAllowedMembers"):
            self.assertEqual(social.DEFAULT_LIMITS[key], [])
        status, payload, _ = self.post_friend()
        self.assertEqual(status, 403)
        self.assertEqual(payload["blockedBy"], "switch")
        caps = self.svc.capabilities()
        self.assertFalse(caps["friendAdd"]["enabled"])
        self.assertFalse(caps["groupInvite"]["enabled"])
        self.assertNotIn("friendAddAllowedNicknames", json.dumps(caps))
        self.assertEqual(self.worker.calls, [])

    def test_corrupt_file_reads_as_off(self):
        (self.home / "state" / "social-limits.json").write_text("{not json", encoding="utf-8")
        status, payload, _ = self.post_friend()
        self.assertEqual(status, 403)
        self.assertIn("invalid", self.svc.limits()["fileState"])

    def test_wrong_types_read_as_off(self):
        self.limits(friendAddEnabled="yes")
        self.assertFalse(self.svc.limits()["friendAddEnabled"])

    def test_hot_reload_without_restart(self):
        self.assertFalse(self.svc.limits()["friendAddEnabled"])
        self.limits()
        self.assertTrue(self.svc.limits()["friendAddEnabled"])
        self.limits(friendAddEnabled=False)
        self.assertFalse(self.svc.limits()["friendAddEnabled"])
        self.limits(friendAddDailyLimit=1)
        self.assertEqual(self.svc.limits()["friendAddDailyLimit"], 1)

    def test_expires_at_switches_everything_off(self):
        self.limits(expiresAt=datetime.fromtimestamp(T0 + 60, timezone.utc).isoformat())
        self.assertTrue(self.svc.limits()["friendAddEnabled"])
        self.clock.advance(61)
        lim = self.svc.limits()
        self.assertFalse(lim["friendAddEnabled"])
        self.assertEqual(lim["groupInviteAllowedMembers"], [])
        self.limits(expiresAt="garbage")
        self.assertFalse(self.svc.limits()["groupInviteEnabled"])

    def test_watched_groups_default_file_registers_three_groups(self):
        data = json.loads((self.home / "state" / "social-watched-groups.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(data["groups"]),
                         sorted(["90000000001@chatroom", "90000000002@chatroom", "90000000003@chatroom"]))
        self.assertEqual(sorted(g["name"] for g in data["groups"].values()),
                         sorted(["示例学习群", "客户沟通群A", "客户沟通群B"]))


# ======================================================================= validation
class TestValidation(ServiceCase):
    def test_execute_without_confirmation_is_only_a_dry_run(self):
        self.limits()
        self.worker.script["social_plan"] = {"card": {"localId": 8}, "alreadyFriend": False}
        for over in ({"confirmation": "EXECUTE"}, {"userCommandSeq": "123"}, {"confirmation": None},
                     {"userCommandSeq": None}):
            status, payload, _ = self.post_friend(**over)
            self.assertEqual(status, 200, over)
            self.assertEqual(payload["status"], "planned", over)
            self.assertEqual(payload["mode"], "plan", over)
            self.assertEqual(payload["requestedMode"], "execute", over)
            self.assertIn("only a dry run", payload["dryRunOnly"])
            self.assertIs(payload["dispatchAttempted"], False)
            self.assertTrue(payload["wouldDo"])
        # only the read-only plan worker ran; nothing reached the UI, the ledger or the admin ops table
        self.assertEqual(set(self.worker.ops()), {"social_plan"})
        self.assertTrue(all(c["priority"] == "read" for c in self.worker.calls))
        self.assertIsNone(self.svc.store.get(KEY))
        with self.svc.store.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ops").fetchone()[0], 0)

    def test_no_mode_is_only_a_dry_run(self):
        self.worker.script["social_plan"] = {"toAdd": ["samplecat", BOT]}
        body = invite_body(mode="plan")
        del body["mode"]
        status, payload, _ = self.svc.handle_post(social.INVITE_PATH, body, "")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "planned")
        self.assertIsNone(payload["requestedMode"])
        self.assertIn("no mode given", payload["dryRunOnly"])
        self.assertEqual(self.worker.ops(), ["social_plan"])
        # an execute-shaped invite without confirmation is also only planned
        body = invite_body()
        del body["confirmation"]
        status, payload, _ = self.svc.handle_post(social.INVITE_PATH, body, "gi-execute-" + "d" * 24)
        self.assertEqual((status, payload["status"]), (200, "planned"))
        self.assertEqual(self.worker.ops(), ["social_plan", "social_plan"])

    def test_bad_requests(self):
        cases = [friend_body(mode="go"), friend_body(source={"kind": "search", "query": "x"}),
                 friend_body(expectedNickname=" 示例服务号"), friend_body(source={"kind": "card", "chatId": "a@chatroom",
                                                                             "localId": 8})]
        for body in cases:
            status, _, _ = self.svc.handle_post(social.FRIEND_PATH, body, KEY)
            self.assertEqual(status, 400, body)
        status, _, _ = self.svc.handle_post(social.INVITE_PATH, invite_body(
            members=[{"username": "gh_abc", "expectedName": "x"}]), KEY)
        self.assertEqual(status, 400)
        status, _, _ = self.svc.handle_post(social.INVITE_PATH, invite_body(
            members=[{"username": "samplecat", "expectedName": "王 六"}]), KEY)
        self.assertEqual(status, 400)

    def test_preflight_and_execute_need_a_key(self):
        self.limits()
        status, payload, _ = self.post_friend(mode="preflight", key="")
        self.assertEqual(status, 400)


# ======================================================================= plan
class TestPlan(ServiceCase):
    def test_plan_is_read_only_and_needs_no_switch(self):
        self.worker.script["social_plan"] = {"card": {"localId": 8}, "alreadyFriend": False}
        status, payload, _ = self.post_friend(mode="plan", key="")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "planned")
        self.assertIs(payload["dispatchAttempted"], False)
        self.assertEqual(payload["commandText"], "/加好友 示例服务号")
        self.assertFalse(payload["gates"]["enabled"])
        self.assertEqual(self.worker.calls[0]["priority"], "read")
        self.assertIsNone(self.svc.store.get(KEY))
        with self.svc.store.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ops").fetchone()[0], 0)
        # logged
        lines = (self.home / "state" / "social-actions.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[-1])["status"], "planned")
        self.assertNotIn("我是示例用户", lines[-1])

    def test_invite_plan_reports_watch_gate(self):
        self.worker.script["social_plan"] = {"toAdd": ["samplecat", BOT]}
        status, payload, _ = self.post_invite(mode="plan")
        self.assertEqual(status, 200)
        self.assertTrue(payload["watchGate"]["ackRequired"])
        self.assertFalse(payload["watchGate"]["ackOk"])
        self.assertEqual(payload["commandText"], "/拉群 示例学习群 王六 示例服务号")


# ======================================================================= gates
class TestGates(ServiceCase):
    def test_allow_lists(self):
        self.limits(friendAddAllowedNicknames=["别人"])
        self.assertEqual(self.post_friend()[0], 403)
        self.limits(friendAddAllowedSources=["samplecat:9"])
        self.assertEqual(self.post_friend()[0], 403)
        self.limits(friendVerifyTexts=["别的"])
        self.assertEqual(self.post_friend()[0], 403)
        self.limits(groupInviteAllowedMembers=["samplecat"])
        status, payload, _ = self.post_invite()
        self.assertEqual(status, 403)
        self.assertEqual(self.worker.calls, [])

    def test_watch_ack_gate(self):
        self.limits()
        self.worker.script["social_execute"] = {"status": "verified", "dispatchAttempted": True,
                                                "inviteSubmitted": True, "verified": True}
        status, payload, _ = self.post_invite(watchAck=None)
        self.assertEqual(status, 403)
        self.assertEqual(payload["blockedBy"], "watchAck")
        status, payload, _ = self.post_invite(watchAck={"ignoresMembers": ["samplecat"]})
        self.assertEqual(status, 403)
        status, payload, _ = self.post_invite()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["status"], "verified")

    def test_watch_file_hot_and_fail_closed(self):
        self.limits(groupInviteAllowedGroups=["11111@chatroom"])
        body = dict(groupId="11111@chatroom", watchAck=None)
        self.worker.script["social_execute"] = {"status": "verified", "dispatchAttempted": True, "verified": True}
        self.assertEqual(self.post_invite(**body)[0], 200)   # not registered
        (self.home / "state" / "social-watched-groups.json").write_text("broken", encoding="utf-8")
        st = (self.home / "state" / "social-watched-groups.json").stat()
        os.utime(self.home / "state" / "social-watched-groups.json", ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        status, payload, _ = self.post_invite(key="gi-execute-" + "d" * 24, **body)
        self.assertEqual(status, 403)
        self.assertTrue(payload["watchGate"]["failClosed"])

    def test_writes_paused_and_unknown_owner(self):
        self.limits()
        (self.home / "state" / "WRITES_PAUSED").write_text("{}", encoding="utf-8")
        status, payload, _ = self.post_friend()
        self.assertEqual((status, payload["blockedBy"]), (423, "writesPaused"))
        (self.home / "state" / "WRITES_PAUSED").unlink()
        self.app.account = None
        status, payload, _ = self.post_friend(mode="preflight", key=KEY)
        self.assertEqual((status, payload["blockedBy"]), (423, "ownerUnknown"))
        self.assertEqual(self.worker.calls, [])


# ======================================================================= execute / ledger
class TestExecute(ServiceCase):
    def setUp(self):
        super().setUp()
        self.limits()

    def test_requested_then_replay_without_ui(self):
        self.worker.script["social_execute"] = {"status": "requested", "dispatchAttempted": True,
                                                "requestSent": True, "snapshot": {"friends": ["a"], "cardV3": "v3_x"}}
        status, payload, _ = self.post_friend()
        self.assertEqual(status, 202)
        self.assertEqual(payload["status"], "requested")
        self.assertTrue(payload["requestSent"])
        call = self.worker.calls[-1]
        self.assertEqual((call["op"], call["priority"], call["timeout"], call["lockWait"]),
                         ("social_execute", "ui", 135, 15.0))
        self.assertEqual(call["payload"]["commandSeq"], SEQ1)
        self.assertEqual(call["payload"]["commandText"], "/加好友 示例服务号")
        # admin ledger: kind friendAdd (never groupCreate), outcome requested, command used
        ops = self.admin.ops(key=KEY)
        self.assertIn("friendAdd", json.dumps(ops, ensure_ascii=False))
        with self.admin.store.tx() as db:
            row = db.execute("SELECT kind, status FROM ops WHERE key=?", (KEY,)).fetchone()
            claim = db.execute("SELECT status FROM command_claims WHERE seq=?", (SEQ1,)).fetchone()
        self.assertEqual((row["kind"], row["status"]), ("friendAdd", "requested"))
        self.assertEqual(claim["status"], "used")
        n = len(self.worker.calls)
        status, payload, _ = self.post_friend()
        self.assertEqual((status, payload["replayed"]), (202, True))
        self.assertEqual(len(self.worker.calls), n)

    def test_key_conflict(self):
        self.worker.script["social_execute"] = {"status": "requested", "dispatchAttempted": True}
        self.post_friend()
        status, payload, _ = self.post_friend(verifyText="我是示例用户", source={"kind": "card", "chatId": "samplecat",
                                                                               "localId": 9})
        self.assertEqual((status, payload["status"]), (409, "key_conflict"))

    def test_plan_then_preflight_then_execute_with_one_command(self):
        self.worker.script.update({"social_plan": {"card": {}}, "social_preflight": {"status": "preflight_ok"},
                                   "social_execute": {"status": "requested", "dispatchAttempted": True}})
        self.assertEqual(self.post_friend(mode="plan", key="fa-plan-" + "a" * 24)[0], 200)
        self.assertEqual(self.post_friend(mode="preflight", key="fa-preflight-" + "a" * 24)[0], 200)
        self.assertEqual(self.post_friend()[0], 202)
        self.assertEqual(self.worker.ops(), ["social_plan", "social_preflight", "social_execute"])
        with self.svc.store.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ops").fetchone()[0], 1)

    def test_at_most_two_attempts_and_retry_rules(self):
        self.worker.script["social_execute"] = {"status": "failed_retryable", "dispatchAttempted": False}
        self.assertEqual(self.post_friend()[0], 503)
        self.clock.advance(10)
        self.assertEqual(self.post_friend()[0], 503)   # same command: nothing was dispatched
        self.clock.advance(10)
        status, payload, _ = self.post_friend()
        self.assertEqual((status, payload["status"]), (409, "alreadyDone"))
        self.assertEqual(self.worker.ops().count("social_execute"), 2)

    def test_aborted_unsent_retry_needs_new_command_and_interval_no_cooldown(self):
        self.worker.script["social_execute"] = {"status": "aborted_unsent", "dispatchAttempted": True,
                                                "requestSent": False}
        self.assertEqual(self.post_friend()[0], 200)
        with self.svc.store.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM targets").fetchone()[0], 0)  # no cooldown
        self.clock.advance(700)
        status, payload, _ = self.post_friend()            # same hand-typed command
        self.assertEqual(status, 403)
        status, payload, _ = self.post_friend(key=KEY, userCommandSeq=SEQ2) if False else (None, None, None)
        # a new command 10 s after the first attempt: the 600 s interval applies
        svc2_clock_back = self.clock.t
        self.clock.t = T0 + 10
        status, payload, _ = self.post_friend(userCommandSeq=SEQ2)
        self.assertEqual(status, 429)
        self.clock.t = svc2_clock_back
        self.worker.script["social_execute"] = {"status": "requested", "dispatchAttempted": True}
        status, payload, _ = self.post_friend(userCommandSeq=SEQ2)
        self.assertEqual(status, 202, payload)
        self.assertEqual(payload["attempts"], 2)

    def test_worker_refusal_before_ui_leaves_no_trace(self):
        self.worker.script["social_execute"] = {"status": "rejected", "dispatchAttempted": False,
                                                "stage": "user_command", "httpStatus": 403,
                                                "error": "the command names a different nickname"}
        status, payload, _ = self.post_friend()
        self.assertEqual(status, 403)
        self.assertIsNone(self.svc.store.get(KEY))
        with self.svc.store.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM targets").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM slots WHERE status IN ('reserved','consumed')")
                             .fetchone()[0], 0)
        with self.admin.store.tx() as db:
            self.assertIsNone(db.execute("SELECT * FROM command_claims WHERE seq=?", (SEQ1,)).fetchone())
        # a corrected command may run at once with the same key
        self.worker.script["social_execute"] = {"status": "requested", "dispatchAttempted": True}
        self.assertEqual(self.post_friend(userCommandSeq=SEQ2)[0], 202)

    def test_command_claimed_by_another_key(self):
        self.worker.script["social_execute"] = {"status": "requested", "dispatchAttempted": True}
        self.post_friend()
        self.clock.advance(700)
        status, payload, _ = self.post_invite()   # SEQ1 already used by the friend request
        self.assertEqual(status, 403)
        self.assertEqual(payload["blockedBy"], "userCommand")


# ======================================================================= objects / limits
class TestObjects(ServiceCase):
    def setUp(self):
        super().setUp()
        self.limits(friendAddMinIntervalSeconds=0, friendAddDailyLimit=20)

    def test_blocking_states_block_other_keys(self):
        for state, code in (("requested", "cooldown"), ("indeterminate", "targetBusy"),
                            ("verified", "alreadyDone"), ("unsafe_state", "targetBusy")):
            with self.subTest(state=state):
                home = pathlib.Path(tempfile.mkdtemp())
                admin = agentx_admin.AdminService(FakeApp(), home=home, config={}, clock=self.clock)
                worker = FakeWorker()
                svc = social.SocialService(home, worker, admin, clock=self.clock)
                (home / "state" / "social-limits.json").write_text(
                    (self.home / "state" / "social-limits.json").read_text(encoding="utf-8"), encoding="utf-8")
                worker.script["social_execute"] = {"status": state, "dispatchAttempted": True}
                svc.handle_post(social.FRIEND_PATH, friend_body(), KEY)
                (home / "state" / "SOCIAL_UNSAFE").unlink(missing_ok=True)
                status, payload, _ = svc.handle_post(social.FRIEND_PATH, friend_body(userCommandSeq=SEQ2), KEY2)
                self.assertEqual((status, payload["status"]), (409, code))
                self.assertEqual(worker.ops().count("social_execute"), 1)

    def test_requested_cooldown_expires_after_24h(self):
        self.worker.script["social_execute"] = {"status": "requested", "dispatchAttempted": True}
        self.post_friend()
        self.clock.advance(24 * 3600 + 1)
        self.assertEqual(self.post_friend(key=KEY2, userCommandSeq=SEQ2)[0], 202)

    def test_stale_in_progress_turns_indeterminate_and_still_blocks(self):
        with self.svc.store.tx(immediate=True) as db:
            db.execute("INSERT INTO targets(target,kind,key,status,updated_ts) VALUES(?,?,?,?,?)",
                       ("card:samplecat:8", "friendAdd", "crashed-key-000000000", "in_progress", T0 - 400))
        status, payload, _ = self.post_friend()
        self.assertEqual((status, payload["targetStatus"]), (409, "indeterminate"))

    def test_concurrent_keys_on_one_object_only_one_begins(self):
        req = social.validate("friendAdd", friend_body())
        lim = self.svc.limits()
        results = []
        barrier = threading.Barrier(2)

        def go(key):
            barrier.wait()
            try:
                self.svc._begin(key, "friendAdd", req, social.request_hash("friendAdd", req), lim)
                results.append("ok")
            except social.SocialError as exc:
                results.append(exc.status)
        threads = [threading.Thread(target=go, args=(k,)) for k in (KEY, KEY2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), ["ok", "targetBusy"])

    def test_one_social_ui_request_at_a_time(self):
        started, release = threading.Event(), threading.Event()

        def slow(op, payload):
            started.set()
            release.wait(300)
            return {"status": "preflight_ok"}
        self.worker.script["social_preflight"] = slow
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("a", self.post_friend(mode="preflight", key=KEY)))
        t.start()
        self.assertTrue(started.wait(300))
        self.clock.advance(120)
        status, payload, _ = self.post_invite(mode="preflight", key="gi-preflight-" + "e" * 24)
        release.set()
        t.join()
        self.assertEqual((status, payload["status"]), (409, "targetBusy"))
        self.assertEqual(out["a"][0], 200)


class TestRateLimits(ServiceCase):
    def test_daily_and_interval_with_retry_after(self):
        self.limits(friendAddDailyLimit=1)
        self.worker.script["social_execute"] = {"status": "requested", "dispatchAttempted": True}
        self.assertEqual(self.post_friend()[0], 202)
        self.clock.advance(30)
        self.limits(friendAddDailyLimit=1, friendAddAllowedNicknames=["示例服务号", "别人"],
                    friendAddAllowedSources=["samplecat:8", "samplecat:9"])
        status, payload, headers = self.svc.handle_post(social.FRIEND_PATH, friend_body(
            expectedNickname="别人", source={"kind": "card", "chatId": "samplecat", "localId": 9},
            userCommandSeq=SEQ2), KEY2)
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)

    def test_preflight_limit(self):
        self.limits(preflightDailyLimit=1, preflightMinIntervalSeconds=60)
        self.worker.script["social_preflight"] = {"status": "preflight_ok"}
        self.assertEqual(self.post_friend(mode="preflight")[0], 200)
        status, payload, headers = self.post_friend(mode="preflight")
        self.assertEqual(status, 429)


# ======================================================================= unsafe / killed worker
class TestUnsafe(ServiceCase):
    def setUp(self):
        super().setUp()
        self.limits()

    def test_unsafe_result_blocks_later_requests(self):
        self.worker.script["social_preflight"] = {"status": "unsafe_state", "unsafeChecks": ["chatRestored"],
                                                  "stage": "unsafe_state"}
        status, payload, _ = self.post_friend(mode="preflight")
        self.assertEqual((status, payload["status"]), (200, "unsafe_state"))
        data = json.loads((self.home / "state" / "SOCIAL_UNSAFE").read_text(encoding="utf-8"))
        self.assertEqual(data["failed"], ["chatRestored"])
        self.clock.advance(100)
        self.assertEqual(self.post_friend(mode="preflight")[0], 423)
        self.assertEqual(self.post_friend()[0], 423)
        self.worker.script["social_plan"] = {"card": {}}
        self.assertEqual(self.post_friend(mode="plan")[0], 200)   # plan never touches the UI
        self.svc.clear_unsafe("checked by hand")
        self.assertFalse((self.home / "state" / "SOCIAL_UNSAFE").exists())

    def test_killed_worker_cleans_up_first_then_sets_unsafe(self):
        order = []

        def cleanup(op, payload):
            order.append(("cleanup", (self.home / "state" / "SOCIAL_UNSAFE").exists()))
            return {"ok": True, "closed": []}
        self.worker.script["social_execute"] = WorkerError("Bridge operation timed out after 120s",
                                                           {"stage": "worker_timeout", "dispatchAttempted": None})
        self.worker.script["social_cleanup"] = cleanup
        status, payload, _ = self.post_friend()
        self.assertEqual(payload["status"], "indeterminate")
        self.assertEqual(order, [("cleanup", False)])
        self.assertTrue((self.home / "state" / "SOCIAL_UNSAFE").exists())
        cleanup_call = self.worker.calls[-1]
        self.assertEqual((cleanup_call["op"], cleanup_call["timeout"], cleanup_call["lockWait"]),
                         ("social_cleanup", social.CLEANUP_TIMEOUT_S, social.CLEANUP_LOCK_WAIT_S))
        record = self.svc.store.get(KEY)
        self.assertEqual(record["status"], "indeterminate")

    def test_lock_timeout_is_retryable(self):
        self.worker.script["social_execute"] = WorkerError("Timed out waiting for the gateway worker lock",
                                                           {"stage": "gateway_lock", "dispatchAttempted": False})
        status, payload, _ = self.post_friend()
        self.assertEqual((status, payload["status"], payload["dispatchAttempted"]), (503, "failed_retryable", False))
        self.assertFalse((self.home / "state" / "SOCIAL_UNSAFE").exists())

    def test_rate_warning_freezes_friend_adds(self):
        self.worker.script["social_execute"] = {"status": "aborted_unsent", "dispatchAttempted": True,
                                                "requestSent": False, "rateWarning": "频繁"}
        self.post_friend()
        self.clock.advance(700)
        status, payload, _ = self.post_friend(key=KEY2, userCommandSeq=SEQ2)
        self.assertEqual((status, payload["blockedBy"]), (423, "socialFrozen"))
        self.clock.advance(86400)
        self.assertIsNone(self.svc.frozen_until())


class TestReadbackGet(ServiceCase):
    def test_get_upgrades_requested_to_verified(self):
        self.limits()
        self.worker.script["social_execute"] = {"status": "requested", "dispatchAttempted": True,
                                                "requestSent": True,
                                                "snapshot": {"friends": ["x"], "cardV3": "v3_1", "nickname": "示例服务号"}}
        self.post_friend()
        self.worker.script["social_readback"] = {"verified": False, "newFriends": 0}
        status, payload, _ = self.svc.handle_get(social.FRIEND_PATH, {"key": KEY})
        self.assertEqual((status, payload["status"]), (200, "requested"))
        self.assertEqual(self.worker.calls[-1]["payload"]["snapshot"]["friends"], ["x"])
        self.assertEqual(self.worker.calls[-1]["priority"], "read")
        self.worker.script["social_readback"] = {"verified": True, "friendWxid": BOT}
        status, payload, _ = self.svc.handle_get(social.FRIEND_PATH, {"key": KEY})
        self.assertEqual((payload["status"], payload["friendWxid"]), ("verified", BOT))
        self.assertEqual(self.svc.handle_get(social.INVITE_PATH, {"key": KEY})[0], 404)
        self.assertEqual(self.svc.handle_get(social.FRIEND_PATH, {"key": "short"})[0], 400)


# ======================================================================= admin wiring
class TestAdminWiring(unittest.TestCase):
    def test_kinds_outcomes_and_jobs(self):
        self.assertIsNone(agentx_admin.KIND_LANE["friendAdd"])
        self.assertIsNone(agentx_admin.KIND_LANE["groupInvite"])
        self.assertEqual(agentx_admin.WRITE_PATHS["/v1/contacts/friend-requests"], ("friendAdd", None))
        self.assertEqual(agentx_admin.WRITE_PATHS["/v1/groups/invite"], ("groupInvite", "groupId"))
        for status in ("requested", "needsOwnerApproval", "inviteRequiresConsent", "aborted_unsent",
                       "unsafe_state"):
            self.assertEqual(agentx_admin.classify_outcome(200, {"status": status}), status)
        self.assertNotIn("friendAdd", agentx_admin.QUEUEABLE_KINDS)
        self.assertNotIn("groupInvite", agentx_admin.QUEUEABLE_KINDS)
        home = pathlib.Path(tempfile.mkdtemp())
        admin = agentx_admin.AdminService(FakeApp(), home=home, config={})
        for kind in ("friendAdd", "groupInvite"):
            with self.assertRaises(ValueError):
                admin.submit_jobs({"jobs": [{"kind": kind, "payload": {}}]}) if hasattr(admin, "submit_jobs") \
                    else admin._prepare_job({"kind": kind, "payload": {}}, None, None)
        # admin.gate accepts the plain targets agentx_social passes (ID_RE)
        self.assertIsNone(admin.gate("friendAdd", "samplecat", KEY, {}))
        self.assertIsNone(admin.gate("groupInvite", STUDY_GROUP, KEY2, {}))

    def test_gateway_branches_before_group_create(self):
        try:
            spec = importlib.util.spec_from_file_location("gateway_social", APP / "gateway.py")
            gateway = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(gateway)
        except ImportError as exc:  # pragma: no cover - psutil only on the gateway host
            self.skipTest(f"gateway import needs the gateway host ({exc})")
        self.assertTrue(set(gateway.SOCIAL_PATHS) <= gateway.GATED_WRITE_PATHS)
        calls = []

        class FakeAdminGate:
            def gate(self, *a, **k):
                calls.append(("gate",) + a)

        fake = types.SimpleNamespace(
            app=types.SimpleNamespace(admin=FakeAdminGate()), headers={"Idempotency-Key": KEY}, auth_role="full",
            _json=lambda status, payload, headers=None: (status, payload))
        fake._social_write = lambda path, body, key, role: calls.append(("social", path, key, role)) or (200, {})
        for path in gateway.SOCIAL_PATHS:
            gateway.Handler._gated_write(fake, path, {"mode": "plan"})
        self.assertEqual([c[0] for c in calls], ["social", "social"])
        self.assertNotIn("groupCreate", json.dumps(calls))


# ======================================================================= worker side: pure logic
class TestCommandMatch(unittest.TestCase):
    FRIEND = {"expectedNickname": "示例服务号"}
    INVITE = {"groupId": STUDY_GROUP, "expectedGroupName": "示例学习群",
              "members": [{"username": "samplecat", "expectedName": "王六"},
                          {"username": BOT, "expectedName": "示例服务号"}]}

    def test_friend_exact_only(self):
        self.assertTrue(sui.match_command("friendAdd", self.FRIEND, "/加好友 示例服务号")["ok"])
        self.assertTrue(sui.match_command("friendAdd", self.FRIEND, "／加好友  示例服务号 ")["ok"])
        for text in ("/加好友 示例公司", "/加好友 示例服务号2", "/加好友示例服务号", "/加好友 示例服务号\nx",
                     "/拉群 示例服务号", "加好友 示例服务号"):
            self.assertFalse(sui.match_command("friendAdd", self.FRIEND, text)["ok"], text)

    def test_invite_exact_member_set(self):
        ok = sui.match_command("groupInvite", self.INVITE, "/拉群 示例学习群 示例服务号 王六")
        self.assertTrue(ok["ok"])
        self.assertTrue(sui.match_command("groupInvite", self.INVITE, f"/拉群 {STUDY_GROUP} 王六 示例服务号")["ok"])
        for text in ("/拉群 示例学习群 王六", "/拉群 示例学习群 王六 示例服务号 孙七", "/拉群 示例 王六 示例服务号",
                     "/拉群 示例学习群 王 示例服务号", "/拉群 示例学习群 王六 王六 示例服务号"):
            self.assertFalse(sui.match_command("groupInvite", self.INVITE, text)["ok"], text)


class FakeDB:
    """contact.db in a temp sqlite file with the columns agentx_social_ui reads."""

    def __init__(self, contacts, rooms=None):
        self.dir = tempfile.mkdtemp()
        path = os.path.join(self.dir, "contact.db")
        conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, local_type INT, alias TEXT, "
            "encrypt_username TEXT, verify_flag INT, remark TEXT, nick_name TEXT, delete_flag INT);"
            "CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, owner TEXT, ext_buffer BLOB);"
            "CREATE TABLE chatroom_member (room_id INT, member_id INT);")
        for row in contacts:
            conn.execute("INSERT INTO contact(username, local_type, alias, encrypt_username, verify_flag, remark, "
                         "nick_name, delete_flag) VALUES(?,?,?,?,?,?,?,0)",
                         (row["username"], row.get("local_type", 1), "", row.get("enc", ""), row.get("verify_flag", 0),
                          row.get("remark", ""), row.get("nick", "")))
        for gid, members in (rooms or {}).items():
            cur = conn.execute("INSERT INTO chat_room(username, owner) VALUES(?, 'someone')", (gid,))
            for user in members:
                mid = conn.execute("SELECT id FROM contact WHERE username=?", (user,)).fetchone()[0]
                conn.execute("INSERT INTO chatroom_member VALUES(?,?)", (cur.lastrowid, mid))
        conn.commit()
        conn.close()
        self._db_files = [("contact/contact.db", path, None)]
        self.unkeyed = []

    def _open(self, rel):
        conn = sqlite3.connect(os.path.join(self.dir, "contact.db"))
        conn.row_factory = sqlite3.Row
        return conn


def invite_db(extra=()):
    contacts = [
        {"username": STUDY_GROUP, "local_type": 2, "nick": "示例学习群"},
        {"username": "samplecat", "remark": "王六", "nick": "孙七"},
        {"username": BOT, "nick": "示例服务号"},
        {"username": "wxid_member1", "local_type": 3, "nick": "Miss Sample"},
    ] + list(extra)
    return FakeDB(contacts, rooms={STUDY_GROUP: ["wxid_member1"]})


class TestPlanInvite(unittest.TestCase):
    REQ = {"groupId": STUDY_GROUP, "expectedGroupName": "示例学习群",
           "members": [{"username": "samplecat", "expectedName": "王六"},
                       {"username": BOT, "expectedName": "示例服务号"}]}

    def plan(self, db, req=None, limits=None):
        reads = types.SimpleNamespace(self_username=lambda db: OWNER)
        bw = types.SimpleNamespace(_session_unread=lambda db, user: 0)
        with mock.patch.object(sui, "_reads", lambda: reads), mock.patch.object(sui, "_bw", lambda: bw):
            return sui.plan_invite(db, req or self.REQ, limits or {"groupInviteMaxGroupSize": 35})

    def test_clean_plan(self):
        plan = self.plan(invite_db())
        self.assertNotIn("refused", plan, plan)
        self.assertEqual(plan["toAdd"], ["samplecat", BOT])
        self.assertEqual(plan["members"][0]["displayName"], "王六")

    def test_display_name_is_remark_first_and_must_equal(self):
        req = dict(self.REQ, members=[{"username": "samplecat", "expectedName": "孙七"}])
        plan = self.plan(invite_db(), req)
        self.assertIn("display name", plan["refused"])

    def test_another_friends_remark_equal_to_the_name_refuses(self):
        # target searched by nickname while another friend's remark is that very name
        plan = self.plan(invite_db([{"username": "wxid_other", "remark": "王六", "nick": "someone"}]))
        self.assertIn("shared by 2 friends", plan["refused"])

    def test_outer_spaces_are_stripped(self):
        plan = self.plan(invite_db([{"username": "wxid_other", "remark": " 王六 ", "nick": "x"}]))
        self.assertIn("shared by 2 friends", plan["refused"])

    def test_same_name_official_account_is_excluded(self):
        plan = self.plan(invite_db([{"username": "gh_example", "local_type": 1, "nick": "示例服务号", "verify_flag": 24},
                                    {"username": "wxid_stranger", "local_type": 3, "nick": "示例服务号"}]))
        self.assertNotIn("refused", plan, plan)
        bot = plan["members"][1]
        self.assertEqual((bot["sameNameFriends"], bot["sameNameOfficialAccounts"]), (1, 1))

    def test_official_target_refused(self):
        req = dict(self.REQ, members=[{"username": "gh_example", "expectedName": "示例服务号"}])
        plan = self.plan(invite_db([{"username": "gh_example", "local_type": 1, "nick": "示例服务号",
                                     "verify_flag": 24}]), req)
        self.assertIn("not a personal friend", plan["refused"])

    def test_group_name_and_size(self):
        plan = self.plan(invite_db(), dict(self.REQ, expectedGroupName="示例"))
        self.assertIn("display name is not expectedGroupName", plan["refused"])
        plan = self.plan(invite_db(), limits={"groupInviteMaxGroupSize": 2})
        self.assertIn("exceed", plan["refused"])

    def test_already_members(self):
        db = FakeDB([{"username": STUDY_GROUP, "local_type": 2, "nick": "示例学习群"},
                     {"username": "samplecat", "remark": "王六", "nick": "孙七"},
                     {"username": BOT, "nick": "示例服务号"}], rooms={STUDY_GROUP: ["samplecat", BOT]})
        plan = self.plan(db)
        self.assertTrue(plan.get("alreadyDone"))
        self.assertEqual(plan["toAdd"], [])


class TestReadbacks(unittest.TestCase):
    def test_friend_snapshot_diff_and_v3(self):
        db = FakeDB([{"username": "wxid_old", "nick": "a"},
                     {"username": BOT, "nick": "示例服务号", "enc": "v3_abc@stranger"}])
        snap = {"friends": ["wxid_old"], "cardV3": "v3_abc", "nickname": "示例服务号"}
        out = sui.friend_readback(db, snap)
        self.assertTrue(out["verified"])
        self.assertEqual(out["friendWxid"], BOT)
        self.assertFalse(sui.friend_readback(db, dict(snap, cardV3="v3_other"))["verified"])
        db2 = FakeDB([{"username": "wxid_old", "nick": "a"}, {"username": BOT, "nick": "示例服务号", "enc": "v3_abc"},
                      {"username": "wxid_twin", "nick": "示例服务号", "enc": "v3_zzz"}])
        self.assertFalse(sui.friend_readback(db2, dict(snap))["verified"])   # two new with that nickname

    def test_invite_sysmsg_template(self):
        sample = ('90000000001@chatroom:\n<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template type='
                  '"tmpl_type_profile"><plain><![CDATA[]]></plain><template><![CDATA[You invited $names$ to the group '
                  'chat]]></template><link_list><link name="names" type="link_profile"><memberlist><member><username>'
                  '<![CDATA[samplecat]]></username><nickname><![CDATA[孙七]]></nickname></member><member><username>'
                  '<![CDATA[wxid_botbotbot1234]]></username></member></memberlist></link></link_list>'
                  '</content_template></sysmsgtemplate></sysmsg>')
        parsed = sui.parse_invite_sysmsg(sample)
        self.assertEqual(parsed["names"], ["samplecat", BOT])
        self.assertTrue(parsed["byMe"])
        zh = sample.replace("You invited $names$ to the group chat", "你邀请$names$加入了群聊")
        self.assertTrue(sui.parse_invite_sysmsg(zh)["byMe"])
        other = sample.replace("You invited", "$username$ invited")
        self.assertFalse(sui.parse_invite_sysmsg(other)["byMe"])
        self.assertIsNone(sui.parse_invite_sysmsg(sample.replace("invited", "changed the name")))

    def test_invite_readback_needs_members_and_no_new_group(self):
        db = FakeDB([{"username": STUDY_GROUP, "local_type": 2, "nick": "示例学习群"},
                     {"username": "samplecat", "remark": "王六"}, {"username": BOT, "nick": "示例服务号"}],
                    rooms={STUDY_GROUP: ["samplecat", BOT]})
        reads = types.SimpleNamespace(self_username=lambda db: OWNER, Shards=None)
        snap = {"groupId": STUDY_GROUP, "rooms": [STUDY_GROUP], "members": [], "toAdd": ["samplecat", BOT], "baselineSeq": 0}
        with mock.patch.object(sui, "_reads", lambda: reads):
            out = sui.invite_readback(db, snap)
            self.assertTrue(out["verified"], out)
            self.assertFalse(sui.invite_readback(db, dict(snap, rooms=[]))["verified"])  # a "new" group appeared
            self.assertFalse(sui.invite_readback(db, dict(snap, toAdd=["samplecat", "wxid_nobody"]))["verified"])


# ======================================================================= worker side: fake UI controls
class Ctl:
    """A tiny fake UIA control."""

    def __init__(self, ctype="TextControl", name="", cls="", aid="", children=(), rect=(0, 0, 100, 20),
                 toggle=None, value=None, settable=True, enabled=True):
        self.ControlTypeName, self.Name, self.ClassName, self.AutomationId = ctype, name, cls, aid
        self.children = list(children)
        self.BoundingRectangle = types.SimpleNamespace(left=rect[0], top=rect[1], right=rect[2], bottom=rect[3])
        self.toggle, self.value, self.settable, self.IsEnabled = toggle, value, settable, enabled

    def GetChildren(self):
        return list(self.children)

    def GetTogglePattern(self):
        if self.toggle is None:
            raise RuntimeError("no toggle pattern")
        ctl = self

        class P:
            @property
            def ToggleState(self):
                return 1 if ctl.toggle else 0

            def Toggle(self):
                ctl.toggle = not ctl.toggle
        return P()

    def GetSelectionItemPattern(self):
        raise RuntimeError("no selection pattern")

    def GetValuePattern(self):
        ctl = self

        class V:
            @property
            def Value(self):
                return ctl.value

            def SetValue(self, text):
                if ctl.settable:
                    ctl.value = text
        return V()


class UiCase(unittest.TestCase):
    def setUp(self):
        sui.CLICKS.clear()
        self.posted = []
        self.sent = []
        win32gui = types.SimpleNamespace(
            PostMessage=lambda *a: self.posted.append(a), SendMessage=lambda *a: self.sent.append(a),
            ScreenToClient=lambda hwnd, pt: pt, IsWindow=lambda h: True, IsWindowVisible=lambda h: False)
        win32con = types.SimpleNamespace(WM_MOUSEMOVE=0x200, WM_LBUTTONDOWN=0x201, WM_LBUTTONUP=0x202,
                                         WM_RBUTTONDOWN=0x204, WM_RBUTTONUP=0x205, MK_LBUTTON=1, MK_RBUTTON=2,
                                         WM_CLOSE=0x10)
        self.mods = mock.patch.dict(sys.modules, {"win32gui": win32gui, "win32con": win32con})
        self.mods.start()
        self.sleep = mock.patch.object(sui.time, "sleep", lambda s: None)
        self.sleep.start()

    def tearDown(self):
        self.sleep.stop()
        self.mods.stop()

    def clicked(self):
        return [c["name"] for c in sui.CLICKS]


def friend_dialog(extra=(), verify_value="我是孙七", settable=True, chat_only_toggle=False, chat_only=True):
    kids = [Ctl("TextControl", "申请添加朋友"), Ctl("TextControl", "发送添加朋友申请"),
            Ctl("EditControl", "", value=verify_value, settable=settable),
            Ctl("TextControl", "设置朋友权限")]
    if chat_only:
        kids.append(Ctl("CheckBoxControl", "仅聊天", toggle=chat_only_toggle))
    kids += [Ctl("CheckBoxControl", "聊天、朋友圈、微信运动等", toggle=True),
             Ctl("ButtonControl", "确定"), Ctl("ButtonControl", "取消")] + list(extra)
    return Ctl("WindowControl", "申请添加朋友", children=kids)


class TestFriendDialog(UiCase):
    def test_happy_path_fills_reads_back_and_presses_confirm_via_postmessage(self):
        root = friend_dialog()
        outcome = {}
        self.assertEqual(sui.handle_friend_dialog(root, 777, "我是示例用户", "chatOnly", outcome), "sent")
        self.assertEqual(root.children[2].value, "我是示例用户")
        self.assertTrue(outcome["verifyTextReadBack"])
        self.assertEqual(outcome["permissionReadBack"], "chatOnly")
        self.assertEqual(self.clicked(), ["确定"])
        self.assertEqual([p[1] for p in self.posted], [0x200, 0x201, 0x202])  # PostMessage move/down/up
        self.assertTrue(all(p[0] == 777 for p in self.posted))
        self.assertEqual(self.sent, [])                                          # never SendMessage
        self.assertNotIn("我是示例用户", json.dumps(outcome["controlDump"], ensure_ascii=False))

    def assertAborted(self, root, stage, permission="chatOnly"):
        outcome = {}
        with self.assertRaises(sui.Refusal) as ctx:
            sui.handle_friend_dialog(root, 777, "我是示例用户", permission, outcome)
        self.assertEqual(ctx.exception.stage, stage)
        self.assertEqual(ctx.exception.status, "aborted_unsent")
        self.assertNotIn("确定", self.clicked())
        self.assertFalse(outcome.get("dispatchAttempted"))
        return outcome

    def test_unknown_control_cancels(self):
        self.assertAborted(friend_dialog([Ctl("ButtonControl", "打招呼并添加")]), "unknown_control")

    def test_rate_warning(self):
        outcome = self.assertAborted(friend_dialog([Ctl("TextControl", "操作过于频繁，请稍后再试")]), "rate_warning")
        self.assertTrue(outcome["rateWarning"])

    def test_verify_text_must_read_back(self):
        self.assertAborted(friend_dialog(settable=False), "verify_readback")

    def test_chat_only_missing_or_unreadable(self):
        self.assertAborted(friend_dialog(chat_only=False), "permission")
        self.assertAborted(friend_dialog(chat_only_toggle=None), "permission_readback")

    def test_as_is_permission_does_not_touch_the_option(self):
        root = friend_dialog(chat_only=False)
        self.assertEqual(sui.handle_friend_dialog(root, 7, "我是示例用户", "asIs", {}), "sent")

    def test_unknown_title(self):
        root = friend_dialog()
        root.children[0].Name = "别的窗口"
        root.children[1].Name = "发送添加朋友申请"
        root.Name = "x"
        # title list contains 发送添加朋友申请 too, so make both unknown
        root.children[1].Name = "说明"
        self.assertAborted(root, "dialog_title")


class TestCleanupButtons(UiCase):
    def test_cleanup_presses_only_cancel_or_close(self):
        import uiautomation  # noqa: F401
    test_cleanup_presses_only_cancel_or_close = None  # replaced below (uiautomation is Windows-only)

    def run_cleanup(self, root, hwnd=55, main=False):
        fake_auto = types.SimpleNamespace(ControlFromHandle=lambda h: root)
        with mock.patch.dict(sys.modules, {"uiautomation": fake_auto}), \
                mock.patch.object(agentx_ui, "_wait_gone", lambda h, t: False):
            if main:
                agentx_ui._ESC_FORBIDDEN.add(hwnd)
            try:
                return sui._press_cancel_or_close(hwnd)
            finally:
                agentx_ui._ESC_FORBIDDEN.discard(hwnd)

    def test_presses_cancel_never_submit(self):
        root = Ctl("WindowControl", children=[Ctl("ButtonControl", n) for n in
                                              ("确定", "完成", "发送", "添加到通讯录", "创建新群", "取消")])
        report = self.run_cleanup(root)
        self.assertEqual(self.clicked(), ["取消"])
        self.assertEqual(report["pressed"], "取消")

    def test_without_cancel_posts_wm_close_to_its_own_window(self):
        root = Ctl("WindowControl", children=[Ctl("ButtonControl", "确定"), Ctl("ButtonControl", "完成")])
        self.run_cleanup(root, hwnd=55)
        self.assertEqual(self.clicked(), [])
        self.assertEqual(self.posted, [(55, 0x10, 0, 0)])

    def test_never_touches_the_main_window(self):
        root = Ctl("WindowControl", children=[Ctl("ButtonControl", "取消")])
        report = self.run_cleanup(root, hwnd=1, main=True)
        self.assertEqual(report.get("skipped"), "main window")
        self.assertEqual((self.clicked(), self.posted), ([], []))

    def test_submit_names_cover_the_blacklist(self):
        for name in ("确定", "完成", "发送", "添加到通讯录", "创建新群", "发送邀请"):
            self.assertIn(name, sui.SUBMIT_NAMES)
        self.assertFalse(set(sui.CANCEL_NAMES + sui.CLOSE_NAMES) & sui.SUBMIT_NAMES)


class TestShareHistory(UiCase):
    def picker(self, *kids):
        return Ctl("WindowControl", "添加群成员", cls=sui.GROUP_PICKER_CLASS, children=list(kids))

    def test_states(self):
        self.assertTrue(sui.share_history_state(self.picker())["ok"])
        ok = sui.share_history_state(self.picker(Ctl("CheckBoxControl", "分享聊天记录", toggle=False)))
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["found"], 1)
        on = sui.share_history_state(self.picker(Ctl("CheckBoxControl", "分享聊天记录", toggle=True)))
        self.assertFalse(on["ok"])
        self.assertIn("ticked", on["reason"])
        unreadable = sui.share_history_state(self.picker(Ctl("CheckBoxControl", "可查看最近聊天记录", toggle=None)))
        self.assertFalse(unreadable["ok"])
        self.assertIn("unseen", unreadable["reason"])
        text_only = sui.share_history_state(self.picker(Ctl("TextControl", "邀请后对方可查看聊天记录")))
        self.assertFalse(text_only["ok"])


class TestCardBubble(UiCase):
    def test_picks_the_bubble_not_the_row(self):
        bubble = Ctl("PaneControl", "示例服务号 个人名片", cls="mmui::ChatCardItem", rect=(60, 0, 300, 80),
                     children=[Ctl("TextControl", "示例服务号", rect=(120, 10, 280, 30))])
        row = Ctl("ListItemControl", "示例服务号 个人名片", cls="mmui::ChatItemView", rect=(0, 0, 1000, 90),
                  children=[Ctl("ButtonControl", "孙七", cls="mmui::ContactHeadView", rect=(10, 0, 50, 40)), bubble])
        self.assertIs(sui.card_click_target(row, "示例服务号"), bubble)
        bare = Ctl("ListItemControl", "示例服务号", rect=(0, 0, 1000, 90))
        with self.assertRaises(sui.Refusal):
            sui.card_click_target(bare, "示例服务号")

    def test_popup_classes(self):
        self.assertEqual(sui.classify_popup(["群聊邀请确认", "向群主描述邀请的理由"]), "needsOwnerApproval")
        self.assertEqual(sui.classify_popup(["对方同意后才会加入", "发送邀请"]), "inviteRequiresConsent")
        self.assertEqual(sui.classify_popup(["随便什么"]), "unknown")


class TestPostMessageOnly(UiCase):
    def test_agentx_ui_post_click_uses_postmessage(self):
        agentx_ui._post_click(9, Ctl(rect=(0, 0, 10, 10)))
        self.assertEqual(len(self.posted), 3)
        self.assertEqual(self.sent, [])

    def test_click_primitive_is_the_only_path(self):
        calls = []
        with mock.patch.object(agentx_ui, "_post_click", lambda hwnd, control: calls.append(hwnd)):
            sui._click(42, Ctl(name="完成"), "picker:完成")
        self.assertEqual(calls, [42])

    def test_source_never_uses_sendmessage_clicks(self):
        source = (APP / "agentx_social_ui.py").read_text(encoding="utf-8")
        code = re.sub(r'"""[\s\S]*?"""', "", source)
        code = "\n".join(line.split("#", 1)[0] for line in code.splitlines())
        for forbidden in ("_post_control_click", "_post_window_click", ".SendMessage(", "_click_main_window_control",
                          "_group_picker_confirm", "_group_picker_window", "_open_group_picker",
                          "_group_picker_cancel"):
            self.assertNotIn(forbidden, code, forbidden)
        self.assertEqual(code.count("._post_click("), 1)   # only inside _click()
        # every click call site goes through _click
        self.assertGreaterEqual(code.count("_click("), 10)


# ======================================================================= round 2 (implementation review)
class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += max(float(s), 0.01)


class Tri(Ctl):
    """Ctl whose toggle pattern exists but may report Indeterminate (2)."""

    def GetTogglePattern(self):
        if self.toggle == "absent":
            return None
        ctl = self

        class P:
            @property
            def ToggleState(self):
                return {True: 1, False: 0}.get(ctl.toggle, 2)
        return P()


class FakeBw:
    def __init__(self, picker=None):
        self.searched = []
        self.picker = picker

    def _group_picker_search(self, picker, query):
        self.searched.append(query)

    def _group_selected_count(self, picker):
        lists = agentx_ui._find_all(picker, lambda c: c.AutomationId == sui.SELECTED_LIST_AID, skip_aids=())
        return len(lists[0].children) if len(lists) == 1 else None


def make_picker(names=("王六", "示例服务号"), extra=()):
    rows = [Ctl("ListItemControl", n, cls=sui.PICKER_ROW_CLASS, rect=(0, 40 * i, 300, 40 * i + 40), toggle=False)
            for i, n in enumerate(names)]
    results = Ctl("ListControl", "", aid="search_list", children=rows)
    selected = Ctl("ListControl", "已选择", aid=sui.SELECTED_LIST_AID, children=[])
    kids = [Ctl("EditControl", "搜索", cls="mmui::XValidatorTextEdit"), results, selected,
            Ctl("ButtonControl", "完成", aid="confirm_btn"), Ctl("ButtonControl", "取消", aid="cancel_btn")]
    picker = Ctl("WindowControl", "添加群成员", cls=sui.GROUP_PICKER_CLASS, children=kids + list(extra))
    return picker, rows, results, selected


class PickerCase(UiCase):
    def setUp(self):
        super().setUp()
        self.sleep.stop()
        self.clock = FakeClock()
        self.p_mono = mock.patch.object(sui.time, "monotonic", self.clock.monotonic)
        self.p_sleep = mock.patch.object(sui.time, "sleep", self.clock.sleep)
        self.p_mono.start()
        self.p_sleep.start()
        self.picker, self.rows, self.results, self.selected = make_picker()
        self.bw = FakeBw(self.picker)
        self.p_bw = mock.patch.object(sui, "_bw", lambda: self.bw)
        self.p_bw.start()
        self.on_click = None
        real_click = sui._click

        def click(hwnd, control, what):
            real_click(hwnd, control, what)
            if self.on_click is not None:
                self.on_click(control, what)
        self.p_click = mock.patch.object(sui, "_click", click)
        self.p_click.start()

    def tearDown(self):
        for p in (self.p_click, self.p_bw, self.p_sleep, self.p_mono):
            p.stop()
        self.sleep.start()
        super().tearDown()

    def tick_ok(self, control, what):
        if what == "picker:candidate":
            control.toggle = True
            self.selected.children.append(Ctl("ListItemControl", control.Name))


class TestPickerIdentity(PickerCase):
    def test_happy_path_ticks_reads_back_row_and_names(self):
        self.on_click = self.tick_ok
        info = sui.tick_member(self.picker, 31, {"expectedName": "王六"}, [], "execute")
        self.assertTrue(info["rowTicked"])
        self.assertEqual(info["selected"], ["王六"])
        info = sui.tick_member(self.picker, 31, {"expectedName": "示例服务号"}, ["王六"], "execute")
        self.assertEqual(sorted(info["selected"]), ["王六", "示例服务号"])
        self.assertEqual(self.clicked(), ["王六", "示例服务号"])
        self.assertTrue(all(p[0] == 31 for p in self.posted))      # PostMessage to the picker only
        self.assertEqual(self.sent, [])
        button = sui.confirm_ready(self.picker, ["王六", "示例服务号"], {})
        self.assertEqual(button.Name, "完成")
        self.assertNotIn("完成", self.clicked())                    # confirm_ready never clicks

    def test_candidate_needs_two_equal_polls_half_a_second_apart(self):
        polls = []
        real = sui._candidate_rows

        def moving(picker):
            polls.append(self.clock.t)
            rows = real(picker)
            if len(polls) <= 3:     # the list is still loading: the row moves every poll
                rows[0].BoundingRectangle = types.SimpleNamespace(left=0, top=len(polls) * 7, right=300,
                                                                  bottom=len(polls) * 7 + 40)
            return rows
        with mock.patch.object(sui, "_candidate_rows", moving):
            row = sui.stable_candidate(self.picker, "王六")
        self.assertIs(row, self.rows[0])
        # polls 1-3 moved the row; the row is returned only once a later poll >= gap after poll 3 agrees
        self.assertGreaterEqual(len(polls), 5)
        self.assertGreaterEqual(polls[-1] - polls[2], sui.CANDIDATE_STABLE_GAP_S)
        self.assertLess(polls[-2] - polls[2], sui.CANDIDATE_STABLE_GAP_S)

    def test_candidate_never_stable_or_ambiguous_raises(self):
        n = {"i": 0}
        real = sui._candidate_rows

        def moving(picker):
            n["i"] += 1
            rows = real(picker)
            rows[0].BoundingRectangle = types.SimpleNamespace(left=0, top=n["i"], right=300, bottom=n["i"] + 40)
            return rows
        with mock.patch.object(sui, "_candidate_rows", moving):
            with self.assertRaises(agentx_ui.UiStepError) as ctx:
                sui.stable_candidate(self.picker, "王六")
        self.assertEqual(ctx.exception.stage, "candidate")
        self.results.children.append(Ctl("ListItemControl", "王六", cls=sui.PICKER_ROW_CLASS, rect=(0, 90, 300, 130)))
        with self.assertRaises(agentx_ui.UiStepError):
            sui.stable_candidate(self.picker, "王六")
        self.assertEqual(self.clicked(), [])

    def test_list_reordered_click_hits_another_row_cancels(self):
        # between the last poll and the click the list re-sorted: the click lands on 示例服务号's row
        def wrong(control, what):
            if what == "picker:candidate":
                other = self.rows[1]
                other.toggle = True
                self.selected.children.append(Ctl("ListItemControl", other.Name))
        self.on_click = wrong
        with self.assertRaises(agentx_ui.UiStepError) as ctx:
            sui.tick_member(self.picker, 31, {"expectedName": "王六"}, [], "execute")
        self.assertEqual(ctx.exception.stage, "selection_readback")
        self.assertNotIn("完成", self.clicked())

    def test_selected_names_do_not_match_cancels(self):
        def odd(control, what):
            if what == "picker:candidate":
                control.toggle = True
                self.selected.children.append(Ctl("ListItemControl", "王六（另一个）"))
        self.on_click = odd
        with self.assertRaises(agentx_ui.UiStepError) as ctx:
            sui.tick_member(self.picker, 31, {"expectedName": "王六"}, [], "execute")
        self.assertEqual(ctx.exception.stage, "selection_names")
        # and the last gate before 完成 refuses a list that is not exactly the requested set
        self.selected.children[:] = [Ctl("ListItemControl", "王六"), Ctl("ListItemControl", "别人")]
        with self.assertRaises(agentx_ui.UiStepError) as ctx:
            sui.confirm_ready(self.picker, ["王六", "示例服务号"], {})
        self.assertEqual(ctx.exception.stage, "selection_names")
        self.selected.children[:] = [Ctl("ListItemControl", "王六")]
        with self.assertRaises(agentx_ui.UiStepError):
            sui.confirm_ready(self.picker, ["王六", "示例服务号"], {})
        self.assertNotIn("完成", self.clicked())

    def test_unreadable_row_state_is_refused_before_any_click(self):
        self.rows[0].toggle = None
        with self.assertRaises(agentx_ui.UiStepError) as ctx:
            sui.tick_member(self.picker, 31, {"expectedName": "王六"}, [], "execute")
        self.assertEqual(ctx.exception.stage, "candidate_state")
        self.assertEqual(self.clicked(), [])

    def test_row_state_from_its_single_checkbox(self):
        row = Ctl("ListItemControl", "王六", cls=sui.PICKER_ROW_CLASS,
                  children=[Ctl("CheckBoxControl", "", toggle=True)])
        self.assertTrue(sui.row_ticked(row))
        row.children.append(Ctl("CheckBoxControl", "", toggle=False))
        self.assertIsNone(sui.row_ticked(row))

    def test_preflight_mode_never_clicks_a_row(self):
        self.on_click = self.tick_ok
        sui.tick_member(self.picker, 31, {"expectedName": "王六"}, [], "preflight")
        self.assertEqual(self.clicked(), [])

    def test_wrong_tick_cancels_the_picker_and_never_presses_done(self):
        """End to end through _run_in_frame: a wrong tick -> cleanup presses 取消, never 完成."""
        def wrong(control, what):
            if what == "picker:candidate":
                self.rows[1].toggle = True
                self.selected.children.append(Ctl("ListItemControl", self.rows[1].Name))
        self.on_click = wrong
        frame = types.SimpleNamespace(hwnd=1, window=Ctl("WindowControl"), driver=None, bad=[],
                                      attach=lambda: None, finish=lambda: list(frame.bad), extra={})

        class Holder:
            def __init__(self, *a, **k):
                self.frame = frame

            def attach(self):
                pass
        visible = {"picker": True}

        def wait_gone(hwnd, t):
            visible["picker"] = False
            return True
        fake_auto = types.SimpleNamespace(ControlFromHandle=lambda h: self.picker)

        def body(fr, outcome):
            state = {"panel": False, "picker": 31, "tops": {1, 31}}
            outcome["cleanup"] = lambda: sui.invite_cleanup(fr, state, {"list": None, "state": {}}, {}, None)
            sui.tick_member(self.picker, 31, {"expectedName": "王六"}, [], "execute")
            sui.confirm_ready(self.picker, ["王六"], outcome)
            raise AssertionError("must not get here")
        with mock.patch.object(sui, "SocialFrame", Holder), \
                mock.patch.dict(sys.modules, {"uiautomation": fake_auto}), \
                mock.patch.object(agentx_ui, "_weixin_top_windows", lambda: [1, 31]), \
                mock.patch.object(agentx_ui, "_visible", lambda h: visible["picker"]), \
                mock.patch.object(agentx_ui, "_wait_gone", wait_gone):
            stage, error, bad, outcome = sui._run_in_frame(None, agentx_ui._PreflightReport("groupInvite"),
                                                           self.clock.t + 100, None, body)
        self.assertEqual(stage, "selection_readback")
        self.assertIn("cleanup:picker cancel", [c["what"] for c in sui.CLICKS])
        self.assertNotIn("完成", self.clicked())
        self.assertTrue(outcome["cleanupReport"]["pickerClosed"])
        self.assertEqual(bad, [])


class TestShareHistoryRound2(UiCase):
    def picker(self, *kids):
        return make_picker(extra=kids)[0]

    def test_unnamed_checkbox_must_read_unticked(self):
        ok = sui.share_history_state(self.picker(Ctl("CheckBoxControl", "", toggle=False)))
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["toggles"], 1)
        unreadable = sui.share_history_state(self.picker(Ctl("CheckBoxControl", "", toggle=None)))
        self.assertFalse(unreadable["ok"])
        self.assertIn("unseen", unreadable["reason"])
        on = sui.share_history_state(self.picker(Ctl("CheckBoxControl", "", toggle=True)))
        self.assertFalse(on["ok"])

    def test_any_toggle_pattern_counts_and_indeterminate_fails(self):
        self.assertFalse(sui.share_history_state(self.picker(Tri("ButtonControl", "", toggle=True)))["ok"])
        self.assertFalse(sui.share_history_state(self.picker(Tri("ButtonControl", "", toggle="?")))["ok"])
        self.assertFalse(sui.share_history_state(self.picker(Ctl("RadioButtonControl", "", toggle=None)))["ok"])
        self.assertTrue(sui.share_history_state(self.picker(Tri("ButtonControl", "x", toggle="absent")))["ok"])

    def test_rows_and_selected_list_are_not_options(self):
        picker, rows, _, selected = make_picker()
        rows[0].toggle = True
        selected.children.append(Ctl("CheckBoxControl", "王六", toggle=True))
        self.assertTrue(sui.share_history_state(picker)["ok"])

    def test_history_text_needs_a_toggle_and_other_types_are_unseen(self):
        label = Ctl("TextControl", "分享最近聊天记录")
        self.assertFalse(sui.share_history_state(self.picker(label))["ok"])
        self.assertTrue(sui.share_history_state(self.picker(label, Ctl("CheckBoxControl", "", toggle=False)))["ok"])
        self.assertFalse(sui.share_history_state(self.picker(Ctl("ButtonControl", "分享聊天记录")))["ok"])


class TestCleanupOnlyOurs(UiCase):
    def windows(self):
        call = Ctl("WindowControl", "语音通话", cls="mmui::VoipWindow",
                   children=[Ctl("ButtonControl", "取消"), Ctl("ButtonControl", "挂断")])
        owner_chat = Ctl("WindowControl", "王六", cls="mmui::ChatSingleWindow",
                         children=[Ctl("ButtonControl", "关闭")])
        profile = Ctl("WindowControl", "", cls="mmui::ProfileWindow",
                      children=[Ctl("PaneControl", "", cls=sui.PROFILE_CLASS), Ctl("ButtonControl", "关闭")])
        return {1: Ctl("WindowControl", "微信"), 77: call, 78: owner_chat, 88: profile}

    def run_cleanup(self, fn):
        wins = self.windows()
        fake_auto = types.SimpleNamespace(ControlFromHandle=lambda h: wins[h])
        with mock.patch.dict(sys.modules, {"uiautomation": fake_auto}), \
                mock.patch.object(agentx_ui, "_weixin_top_windows", lambda: [1, 77, 78, 88]), \
                mock.patch.object(agentx_ui, "_wait_gone", lambda h, t: True), \
                mock.patch.object(agentx_ui, "_visible", lambda h: False), \
                mock.patch.object(agentx_ui, "_chat_info_button", lambda w: None):
            return fn()

    def assertOnlyProfileTouched(self, rep):
        self.assertEqual([c["hwnd"] for c in sui.CLICKS], [88])
        self.assertEqual(self.clicked(), ["关闭"])
        self.assertFalse([p for p in self.posted if p[0] in (77, 78)])     # no click, no WM_CLOSE
        self.assertEqual(sorted(x["hwnd"] for x in rep["notOurs"]), [77, 78])

    def test_friend_cleanup_leaves_unknown_windows_alone(self):
        rep = self.run_cleanup(lambda: sui.cleanup_new_windows({1}))
        self.assertOnlyProfileTouched(rep)
        self.assertEqual(rep["popups"][0]["kind"], "profile")

    def test_invite_cleanup_leaves_unknown_windows_alone(self):
        frame = types.SimpleNamespace(hwnd=1, window=None, driver=None)
        state = {"panel": False, "picker": 0, "tops": {1}}
        rep = self.run_cleanup(lambda: sui.invite_cleanup(frame, state, {"list": None, "state": {}}, {}, None))
        self.assertOnlyProfileTouched(rep)

    def test_killed_worker_cleanup_uses_the_same_rule(self):
        wins = self.windows()
        fake_auto = types.SimpleNamespace(ControlFromHandle=lambda h: wins[h])
        driver_window = types.SimpleNamespace(NativeWindowHandle=1)
        with mock.patch.dict(sys.modules, {"uiautomation": fake_auto}), \
                mock.patch.object(agentx_ui, "_attach", lambda bw: (None, driver_window)), \
                mock.patch.object(agentx_ui, "_bridge", lambda: None), \
                mock.patch.object(agentx_ui, "_weixin_top_windows", lambda: [1, 77, 78, 88]), \
                mock.patch.object(agentx_ui, "_wait_gone", lambda h, t: True):
            out = sui.cleanup_leftovers(None, {})
        self.assertEqual(out["kept"], 2)
        self.assertEqual([c["hwnd"] for c in sui.CLICKS], [88])
        self.assertFalse([p for p in self.posted if p[0] in (77, 78)])

    def test_unclosed_window_of_ours_marks_the_run_unsafe(self):
        self.assertFalse(sui.cleanup_ok({"popups": [{"hwnd": 5, "closed": False}]}))
        self.assertFalse(sui.cleanup_ok({"pickerClosed": False}))
        self.assertFalse(sui.cleanup_ok({"foldRestored": False}))
        self.assertTrue(sui.cleanup_ok({"popups": [{"hwnd": 5, "closed": True}], "notOurs": [{"hwnd": 6}]}))
        frame = types.SimpleNamespace(hwnd=1, bad=[], attach=lambda: None, finish=lambda: list(frame.bad))

        class Holder:
            def __init__(self, *a, **k):
                self.frame = frame

            def attach(self):
                pass

        def body(fr, outcome):
            outcome["cleanup"] = lambda: {"pickerClosed": False}
        with mock.patch.object(sui, "SocialFrame", Holder):
            stage, error, bad, outcome = sui._run_in_frame(None, agentx_ui._PreflightReport("groupInvite"),
                                                           0, None, body)
        self.assertEqual(bad, ["socialCleanup"])


class TestSubmitBudget(unittest.TestCase):
    def test_constants_mirror_the_gateway_and_agentx_ui(self):
        self.assertEqual(sui.WORKER_CLEANUP_RESERVE_S, social.WORKER_CLEANUP_RESERVE_S)
        self.assertEqual(sui.WINDOW_SETTLE_S, agentx_ui.PREFLIGHT_WINDOW_SETTLE_S)
        self.assertGreaterEqual(sui.RESTORE_MIN_S, agentx_ui.PREFLIGHT_SEEK_BUDGET_S)

    def test_post_submit_waits_add_up_and_fit(self):
        """Sum every wait that can follow a submit; with the restore cut at (kill - margin), what is
        left after it fits the margin, and the margin fits the worker's cleanup reserve."""
        friend = sui.post_submit_parts("friendAdd")
        self.assertEqual(friend["popupWait"], sui.POPUP_WAIT_S)
        self.assertEqual(friend["dialogClose"], sui.FRIEND_DIALOG_CLOSE_WAIT_S)
        invite = sui.post_submit_parts("groupInvite")
        self.assertEqual(invite["popupWait"], sui.INVITE_POPUP_WAIT_S)
        self.assertEqual(invite["pickerCancel"], sui.PICKER_CANCEL_S)
        self.assertLess(sui.tail_after_restore_s(), sui.SUBMIT_MARGIN_S)
        self.assertLess(sui.SUBMIT_MARGIN_S, social.WORKER_CLEANUP_RESERVE_S)
        for kind, parts in (("friendAdd", friend), ("groupInvite", invite)):
            total = sum(parts.values())
            self.assertEqual(sui.post_submit_worst_s(kind), total)
            # a submit that passes the gate leaves >= 60 s before it for navigation (execute timeout 135 s)
            self.assertLessEqual(total + sui.SUBMIT_MARGIN_S + 60, social.WORKER_TIMEOUT_S["execute"], kind)
            # and the whole request stays under the proxy timeout
            self.assertLess(social.request_budget_seconds("execute"), social.PROXY_TIMEOUT_S)

    def test_gate_refuses_before_submitting_when_time_is_short(self):
        need = sui.post_submit_worst_s("friendAdd") + sui.SUBMIT_MARGIN_S
        with self.assertRaises(sui.Refusal) as ctx:
            sui.submit_gate("friendAdd", hard=100.0 + need - 1, now=100.0)
        self.assertEqual((ctx.exception.status, ctx.exception.stage), ("aborted_unsent", "submit_budget"))
        self.assertEqual(ctx.exception.extra["submitBudget"]["secondsNeeded"], need)
        view = sui.submit_gate("groupInvite", hard=100.0 + 200, now=100.0)
        self.assertEqual(view["secondsLeft"], 200)

    def test_restore_steps_and_readback_are_cut_to_the_kill_time(self):
        self.assertEqual(sui.restore_budget(None, 20.0), 20.0)
        self.assertEqual(sui.restore_budget(100.0 + 60, 20.0, now=100.0), 20.0)
        self.assertEqual(sui.restore_budget(100.0 + 30, 20.0, now=100.0), 10.0)
        self.assertEqual(sui.restore_budget(100.0 + 10, 20.0, now=100.0), 0.5)
        self.assertEqual(sui.readback_wait(8.0, 100.0 + 15, now=100.0), 5.0)
        self.assertEqual(sui.readback_wait(8.0, 100.0 + 5, now=100.0), 0.0)

    def test_hard_deadline_uses_the_worker_timeout(self):
        fake_psutil = types.SimpleNamespace(Process=lambda: types.SimpleNamespace(create_time=lambda: time.time() - 20))
        with mock.patch.dict(sys.modules, {"psutil": fake_psutil}):
            left = sui.hard_deadline({"workerTimeoutSeconds": 135, "stepBudgetSeconds": 110}) - time.monotonic()
            fallback = sui.hard_deadline({"stepBudgetSeconds": 110}) - time.monotonic()
        self.assertTrue(113 < left < 116, left)
        self.assertTrue(113 < fallback < 116, fallback)

    def test_gate_sits_right_before_each_submit_click(self):
        code = (APP / "agentx_social_ui.py").read_text(encoding="utf-8")
        friend = code[code.index("def friend_flow("):code.index("def _friend_readback(")]
        self.assertLess(friend.index('submit_gate("friendAdd", hard)'), friend.index('"profile:" + ADD_CONTACT_BUTTON'))
        invite = code[code.index("def invite_flow("):code.index("def _invite_readback(")]
        gate = invite.rindex('submit_gate("groupInvite", hard)')
        self.assertLess(invite.index("confirm_ready("), invite.index('"picker:完成"'))
        self.assertLess(gate, invite.index("confirm_ready("))
        self.assertLess(invite.index('submit_gate("groupInvite", hard)'), invite.index("tick_member("))

    def test_payload_carries_the_worker_timeout(self):
        code = (APP / "agentx_social.py").read_text(encoding="utf-8")
        self.assertEqual(code.count('"workerTimeoutSeconds": WORKER_TIMEOUT_S['), 2)


class TestProbeGates(UiCase):
    def test_probe_refuses_when_paused_or_unsafe(self):
        home = pathlib.Path(tempfile.mkdtemp())
        (home / "state").mkdir()
        bw = types.SimpleNamespace(_writes_block_reason=lambda k, t: "writes paused: test", RUNTIME_HOME=home)
        with mock.patch.object(sui, "_bw", lambda: bw), mock.patch.object(agentx_ui, "_PreflightReport",
                                                                          lambda op: None), \
                mock.patch.dict(sys.modules, {"uiautomation": types.SimpleNamespace()}):
            self.assertEqual(sui.probe(None, {"what": "invite_picker", "groupId": STUDY_GROUP})["stage"], "writes_paused")
            bw._writes_block_reason = lambda k, t: None
            (home / "state" / "SOCIAL_UNSAFE").write_text("{}")
            self.assertEqual(sui.probe(None, {"what": "invite_picker", "groupId": STUDY_GROUP})["stage"], "social_unsafe")
        self.assertEqual(sui.CLICKS, [])


# ======================================================================= round 3: after 完成, picker baseline
class TestInviteAfterDone(unittest.TestCase):
    def test_unknown_popup_after_done_is_indeterminate_never_aborted(self):
        out = sui.invite_submitted_status("unknown", {"changed": False, "verified": False})
        self.assertEqual((out["status"], out["inviteSubmitted"], out["readbackPending"]),
                         ("indeterminate", None, True))
        self.assertTrue(out["popupUnrecognised"])
        for popup in (None, "picker_still_open", "unknown"):
            self.assertEqual(sui.invite_submitted_status(popup, {})["status"], "indeterminate")
        # only popups the code recognises, with nothing read back as changed, mean "not sent"
        for popup in sui.INVITE_RECOGNISED_POPUPS:
            self.assertEqual(sui.invite_submitted_status(popup, {"changed": False}),
                             {"status": popup, "inviteSubmitted": False})
            self.assertEqual(sui.invite_submitted_status(popup, {"changed": True})["status"], "indeterminate")
        self.assertEqual(sui.invite_submitted_status("unknown", {"verified": True, "added": ["a"]})["status"],
                         "verified")

    def test_chat_history_popup_is_forced_unknown_and_flow_never_reports_aborted_after_done(self):
        source = (APP / "agentx_social_ui.py").read_text(encoding="utf-8")
        flow = source[source.index("def invite_flow("):source.index("def invite_submitted_status(")]
        after_done = flow[flow.index('outcome["dispatchAttempted"] = True'):]
        self.assertIn('outcome["popup"] = kind = "unknown"', after_done)     # chat-history text -> unknown
        mapping = after_done[after_done.index('if mode == "execute" and outcome.get("dispatchAttempted"):'):
                             after_done.index('elif mode == "execute":')]
        self.assertNotIn("aborted_unsent", mapping)
        self.assertIn("invite_submitted_status(", mapping)
        fn = source[source.index("def invite_submitted_status("):source.index("def _invite_readback(")]
        code = re.sub(r'"""[\s\S]*?"""', "", fn)
        self.assertNotIn("aborted_unsent", code)
        self.assertNotIn("indeterminate", social.NOTHING_SENT)


class TestInviteClaimAfterUnknownPopup(ServiceCase):
    def test_indeterminate_keeps_the_claims_and_blocks_a_second_key(self):
        self.limits(groupInviteMinIntervalSeconds=0)
        result = {"mode": "execute", "dispatchAttempted": True, "verified": False, "popup": "unknown",
                  "snapshot": {"groupId": STUDY_GROUP, "toAdd": ["samplecat", BOT]}}
        result.update(sui.invite_submitted_status("unknown", {"changed": False, "verified": False}))
        self.worker.script["social_execute"] = result
        status, payload, _ = self.post_invite()
        self.assertEqual((status, payload["status"]), (200, "indeterminate"))
        self.assertIsNone(payload.get("inviteSubmitted"))
        with self.svc.store.tx() as db:
            rows = db.execute("SELECT target, status FROM targets").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["status"] == "indeterminate" for r in rows), [dict(r) for r in rows])
        self.clock.advance(700)
        status, payload, _ = self.post_invite(key="gi-execute-" + "e" * 24, userCommandSeq=SEQ2,
                                              members=[{"username": "samplecat", "expectedName": "王六"}],
                                              watchAck={"ignoresMembers": ["samplecat"]})
        self.assertEqual((status, payload["status"]), (409, "targetBusy"))
        self.assertEqual(payload["targetStatus"], "indeterminate")
        self.assertEqual(self.worker.ops().count("social_execute"), 1)


class TestPickerBaselineGate(ServiceCase):
    def setUp(self):
        super().setUp()
        self.limits()
        self.worker.script.update({"social_preflight": {"status": "preflight_ok", "dispatchAttempted": False},
                                   "social_execute": {"status": "verified", "dispatchAttempted": True,
                                                      "inviteSubmitted": True, "verified": True}})

    def assert_blocked(self, mode="execute", key="gi-execute-" + "c" * 24):
        status, payload, _ = self.post_invite(mode=mode, key=key)
        self.assertEqual((status, payload["status"], payload["blockedBy"]), (423, "blocked", "pickerBaseline"),
                         payload)
        return payload

    def assert_no_trace(self):
        self.assertEqual(self.worker.calls, [])
        with self.svc.store.tx() as db:
            for table in ("ops", "targets", "slots"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
        with self.admin.store.tx() as db:
            self.assertIsNone(db.execute("SELECT * FROM command_claims WHERE seq=?", (SEQ1,)).fetchone())

    def test_no_baseline_gives_423_for_preflight_and_execute(self):
        (self.home / "state" / "social-picker-baseline.json").unlink()
        self.assert_blocked(mode="preflight", key="gi-preflight-" + "c" * 24)
        payload = self.assert_blocked()
        self.assertIn("probe", payload["error"])
        self.assert_no_trace()
        # plan still works and shows the gate
        status, payload, _ = self.post_invite(mode="plan", key="gi-plan-" + "c" * 24)
        self.worker.calls.clear()
        self.assertEqual(status, 200)
        self.assertFalse(payload["gates"]["pickerBaseline"]["ok"])
        self.assertFalse(self.svc.capabilities()["groupInvite"]["pickerBaseline"]["ok"])

    def test_different_build_gives_423(self):
        write_baseline(self.home, build="4.2.0.9")
        payload = self.assert_blocked()
        self.assertEqual(payload["pickerBaseline"]["baselineBuild"], "4.2.0.9")
        self.assertEqual(payload["pickerBaseline"]["runningBuild"], "4.2.0.13")
        self.assert_blocked(mode="preflight", key="gi-preflight-" + "c" * 24)
        write_baseline(self.home)
        write_build(self.home, live=False)                      # running build not proven
        self.assert_blocked()
        (self.home / "state" / "weixin-build.json").unlink()
        self.assert_blocked()
        self.assert_no_trace()

    def test_bad_baselines_give_423(self):
        for over in ({"reachedPicker": False}, {"shareHistoryOk": False},
                     {"toggles": [dict(BASE_TOGGLE, checked=None)]}, {"toggles": [dict(BASE_TOGGLE, checked=True)]},
                     {"toggles": []}):
            with self.subTest(over=over):
                write_baseline(self.home, **over)
                self.assert_blocked()
        data = write_baseline(self.home)
        (self.home / "state" / "social-picker-baseline.json").write_text(json.dumps(dict(data, toggles="x")),
                                                                         encoding="utf-8")
        self.assert_blocked()
        (self.home / "state" / "social-picker-baseline.json").write_text("{broken", encoding="utf-8")
        self.assert_blocked()
        self.assert_no_trace()

    def test_zero_toggles_need_the_owners_eye_check(self):
        write_baseline(self.home, toggles=())
        payload = self.assert_blocked()
        self.assertIn("ownerConfirmedNoHiddenOption", payload["error"])
        write_baseline(self.home, toggles=(), ownerConfirmedNoHiddenOption=True)
        self.assertEqual(self.post_invite()[0], 200)

    def test_hot_and_passed_to_the_worker(self):
        (self.home / "state" / "social-picker-baseline.json").unlink()
        self.assert_blocked()
        write_baseline(self.home)                               # no restart
        status, payload, _ = self.post_invite()
        self.assertEqual(status, 200, payload)
        sent = self.worker.calls[-1]["payload"]["pickerBaseline"]
        self.assertEqual(sent["weixinBuild"], "4.2.0.13")
        self.assertEqual(sent["toggles"], [{k: BASE_TOGGLE[k] for k in ("type", "class", "aid", "name")}])
        self.clock.advance(700)
        status, payload, _ = self.post_invite(mode="preflight", key="gi-preflight-" + "f" * 24)
        self.assertEqual(status, 200, payload)
        self.assertIn("pickerBaseline", self.worker.calls[-1]["payload"])

    def test_friend_requests_do_not_need_the_baseline(self):
        (self.home / "state" / "social-picker-baseline.json").unlink()
        self.worker.script["social_execute"] = {"status": "requested", "dispatchAttempted": True}
        self.assertEqual(self.post_friend()[0], 202)


class TestPickerBaselineWorker(UiCase):
    def home(self, build="4.2.0.13", live=True):
        home = pathlib.Path(tempfile.mkdtemp())
        if build is not None:
            write_build(home, build, live)
        else:
            (home / "state").mkdir()
        return home

    def test_worker_guard_refuses_missing_or_other_build(self):
        home = self.home()
        good = {"reachedPicker": True, "weixinBuild": "4.2.0.13", "toggles": []}
        self.assertEqual(sui.picker_baseline_guard({"pickerBaseline": good}, home), good)
        for payload in ({}, {"pickerBaseline": None}, {"pickerBaseline": dict(good, reachedPicker=False)},
                        {"pickerBaseline": dict(good, weixinBuild="4.2.0.9")}):
            with self.subTest(payload=payload):
                with self.assertRaises(sui.Refusal) as cm:
                    sui.picker_baseline_guard(payload, home)
                self.assertEqual((cm.exception.http, cm.exception.status, cm.exception.extra["blockedBy"]),
                                 (423, "blocked", "pickerBaseline"))
        with self.assertRaises(sui.Refusal):
            sui.picker_baseline_guard({"pickerBaseline": good}, self.home(live=False))

    def test_invite_flow_checks_the_baseline_before_any_ui(self):
        source = (APP / "agentx_social_ui.py").read_text(encoding="utf-8")
        flow = source[source.index("def invite_flow("):source.index("def body(frame, outcome):",
                                                                    source.index("def invite_flow("))]
        self.assertIn("picker_baseline_guard(payload)", flow)
        self.assertEqual(source.count("share_history_state(picker, baseline)"), 2)   # open + before 完成

    def test_toggle_set_must_equal_the_baseline(self):
        cb = Ctl("CheckBoxControl", "分享聊天记录", cls="mmui::XCheckBox", aid="share_history_cb", toggle=False)
        base = {"toggles": [{k: BASE_TOGGLE[k] for k in ("type", "class", "aid", "name")}]}
        same = sui.share_history_state(make_picker(extra=[cb])[0], base)
        self.assertTrue(same["ok"], same)
        self.assertTrue(same["baselineDiff"]["same"])
        extra = Ctl("CheckBoxControl", "", cls="mmui::XCheckBox", toggle=False)
        added = sui.share_history_state(make_picker(extra=[cb, extra])[0], base)
        self.assertFalse(added["ok"])
        self.assertEqual(len(added["baselineDiff"]["added"]), 1)
        self.assertIn("baseline", added["reason"])
        gone = sui.share_history_state(make_picker()[0], base)            # zero toggles vs one
        self.assertFalse(gone["ok"])
        self.assertEqual(len(gone["baselineDiff"]["gone"]), 1)
        renamed = Ctl("CheckBoxControl", "分享最近聊天记录", cls="mmui::XCheckBox", aid="share_history_cb",
                      toggle=False)
        self.assertFalse(sui.share_history_state(make_picker(extra=[renamed])[0], base)["ok"])
        # an empty baseline (owner-confirmed) still fails on any toggle that appears
        self.assertFalse(sui.share_history_state(make_picker(extra=[cb])[0], {"toggles": []})["ok"])
        self.assertTrue(sui.share_history_state(make_picker()[0], {"toggles": []})["ok"])

    def test_gateway_and_worker_signatures_agree(self):
        item = {"type": "CheckBoxControl", "class": "c" * 50, "aid": "a" * 50, "name": "n" * 40, "checked": False}
        self.assertEqual(sui.toggle_signature(item), social._toggle_sig(item))
        self.assertEqual(sui.PICKER_BASELINE_FILE, social.PICKER_BASELINE_FILE)
        self.assertEqual(sui.WEIXIN_BUILD_FILE, social.WEIXIN_BUILD_FILE)

    def test_probe_writes_a_baseline_the_gateway_accepts(self):
        home = self.home()
        cb = Ctl("CheckBoxControl", "分享聊天记录", cls="mmui::XCheckBox", aid="share_history_cb", toggle=False)
        picker = make_picker(extra=[cb])[0]
        share = sui.share_history_state(picker)
        out = sui.write_picker_baseline(home, picker, share, STUDY_GROUP)
        self.assertTrue(out["written"], out)
        data = json.loads((home / "state" / "social-picker-baseline.json").read_text(encoding="utf-8"))
        self.assertEqual((data["weixinBuild"], data["reachedPicker"], data["toggleCount"]), ("4.2.0.13", True, 1))
        self.assertEqual(data["probeGroup"], "…room")
        self.assertNotIn(STUDY_GROUP, json.dumps(data, ensure_ascii=False))
        view = social.read_picker_baseline(home / "state")
        self.assertTrue(view["ok"], view)
        self.assertTrue(sui.share_history_state(picker, {"toggles": view["toggles"]})["ok"])
        # second probe keeps the previous file as .prev
        sui.write_picker_baseline(home, picker, share, STUDY_GROUP)
        self.assertTrue((home / "state" / "social-picker-baseline.json.prev").exists())

    def test_probe_does_not_write_without_build_or_on_the_wrong_window(self):
        picker = make_picker()[0]
        share = sui.share_history_state(picker)
        home = self.home(build=None)
        self.assertFalse(sui.write_picker_baseline(home, picker, share, STUDY_GROUP)["written"])
        home = self.home()
        create = Ctl("WindowControl", sui.CREATE_GROUP_PICKER_NAME, cls=sui.GROUP_PICKER_CLASS)
        self.assertFalse(sui.write_picker_baseline(home, create, share, STUDY_GROUP)["written"])
        other = Ctl("WindowControl", "x", cls="mmui::Other")
        self.assertFalse(sui.write_picker_baseline(home, other, share, STUDY_GROUP)["written"])
        self.assertFalse((home / "state" / "social-picker-baseline.json").exists())


class TestBaselineMismatchCancels(PickerCase):
    def test_different_toggle_set_cancels_the_picker_and_never_presses_done(self):
        """End to end through _run_in_frame: the picker's toggles differ from the baseline -> 取消, never 完成."""
        self.picker.children.append(Ctl("CheckBoxControl", "", cls="mmui::XCheckBox", toggle=False))
        base = {"toggles": [{k: BASE_TOGGLE[k] for k in ("type", "class", "aid", "name")}]}
        frame = types.SimpleNamespace(hwnd=1, window=Ctl("WindowControl"), driver=None, bad=[],
                                      attach=lambda: None, finish=lambda: list(frame.bad), extra={})

        class Holder:
            def __init__(self, *a, **k):
                self.frame = frame

            def attach(self):
                pass
        visible = {"picker": True}

        def wait_gone(hwnd, t):
            visible["picker"] = False
            return True
        fake_auto = types.SimpleNamespace(ControlFromHandle=lambda h: self.picker)

        def body(fr, outcome):
            state = {"panel": False, "picker": 31, "tops": {1, 31}}
            outcome["cleanup"] = lambda: sui.invite_cleanup(fr, state, {"list": None, "state": {}}, {}, None)
            sui.confirm_ready(self.picker, [], outcome, base)
            raise AssertionError("must not get here")
        with mock.patch.object(sui, "SocialFrame", Holder), \
                mock.patch.dict(sys.modules, {"uiautomation": fake_auto}), \
                mock.patch.object(agentx_ui, "_weixin_top_windows", lambda: [1, 31]), \
                mock.patch.object(agentx_ui, "_visible", lambda h: visible["picker"]), \
                mock.patch.object(agentx_ui, "_wait_gone", wait_gone):
            stage, error, bad, outcome = sui._run_in_frame(None, agentx_ui._PreflightReport("groupInvite"),
                                                           self.clock.t + 100, None, body)
        self.assertEqual(stage, "share_history")
        self.assertIn("baseline", error)
        self.assertFalse(outcome["shareHistoryBeforeConfirm"]["baselineDiff"]["same"])
        self.assertIn("cleanup:picker cancel", [c["what"] for c in sui.CLICKS])
        self.assertNotIn("完成", self.clicked())
        self.assertTrue(outcome["cleanupReport"]["pickerClosed"])


if __name__ == "__main__":
    unittest.main()
