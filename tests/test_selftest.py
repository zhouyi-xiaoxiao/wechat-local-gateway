"""Unit tests for app/selftest.py (P7).  Bridge + HTTP layers are stubbed; no
Windows modules, no worker processes, no network."""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import selftest as st  # noqa: E402

UTC = timezone.utc
OWNER = st.OWNER_WXID


def dt(*args):
    return datetime(*args, tzinfo=UTC)


def all_features(status="pass", **over):
    out = {k: {"status": status, "checkedAt": "x", "detail": ""} for k in st.FEATURES}
    for k, v in over.items():
        out[k.replace("__", ".")] = {"status": v, "checkedAt": "x", "detail": ""}
    return out


class PathsMixin:
    """Point every RUNTIME_HOME path of the module at a temp dir."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name).resolve()
        self.home = home
        self._saved = {}
        state = home / "state"
        mapping = {
            "RUNTIME_HOME": home, "STATE_DIR": state,
            "SELFTEST_PATH": state / "selftest.json",
            "LAST_CHECK_PATH": state / "selftest-last-check.json",
            "ATTEMPT_PATH": state / "selftest-attempt.json",
            "CONFIG_PATH": state / "selftest-config.json",
            "RUN_LOCK_PATH": state / "selftest.lock",
            "LOG_PATH": state / "selftest.log",
            "BUILD_STATE_PATH": state / "weixin-build.json",
            "WRITES_PAUSED_PATH": state / "WRITES_PAUSED",
            "API_KEY_PATH": home / "api-key.txt",
            "GATEWAY_CONFIG_PATH": home / "config.json",
            "UPLOAD_ROOT": home / "native-files" / "uploads",
            "SELFTEST_UPLOAD_DIR": home / "native-files" / "uploads" / "selftest",
            "ALLOWLIST_PATH": home / "native-files" / "state" / "uia-verified-builds.json",
            "STICKY_FOLD_MARKER_PATH": state / "sticky-fold-expanded.json",
        }
        for name, value in mapping.items():
            self._saved[name] = getattr(st, name)
            setattr(st, name, value)
        state.mkdir(parents=True)
        # these tests cover a gateway whose owner has switched UI writes on
        st.GATEWAY_CONFIG_PATH.write_text('{"allowLegacyUiWrites": true}', encoding="utf-8")

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(st, name, value)
        self.tmp.cleanup()


# ---------------------------------------------------------------------------
# decision logic
# ---------------------------------------------------------------------------

class DailyBoundaryTests(unittest.TestCase):
    def test_summer_bst(self):
        # 2026-07-01 03:40 UTC = 04:40 BST -> today's 04:30 BST = 03:30 UTC
        self.assertEqual(st.daily_boundary(dt(2026, 7, 1, 3, 40)), dt(2026, 7, 1, 3, 30))
        # 03:20 UTC = 04:20 BST -> still yesterday's boundary
        self.assertEqual(st.daily_boundary(dt(2026, 7, 1, 3, 20)), dt(2026, 6, 30, 3, 30))

    def test_winter_gmt(self):
        self.assertEqual(st.daily_boundary(dt(2026, 12, 1, 4, 31)), dt(2026, 12, 1, 4, 30))
        self.assertEqual(st.daily_boundary(dt(2026, 12, 1, 4, 20)), dt(2026, 11, 30, 4, 30))

    def test_transition_days(self):
        # 2026-03-29 clocks go forward at 01:00 UTC; 04:30 BST = 03:30 UTC
        self.assertEqual(st.daily_boundary(dt(2026, 3, 29, 12, 0)), dt(2026, 3, 29, 3, 30))
        # 2026-10-25 clocks go back at 01:00 UTC; 04:30 GMT = 04:30 UTC
        self.assertEqual(st.daily_boundary(dt(2026, 10, 25, 12, 0)), dt(2026, 10, 25, 4, 30))

    def test_rule_fallback_matches_rule_dates(self):
        self.assertEqual(st._uk_offset_rule(dt(2026, 3, 29, 0, 59)), timedelta(0))
        self.assertEqual(st._uk_offset_rule(dt(2026, 3, 29, 1, 0)), timedelta(hours=1))
        self.assertEqual(st._uk_offset_rule(dt(2026, 10, 25, 0, 59)), timedelta(hours=1))
        self.assertEqual(st._uk_offset_rule(dt(2026, 10, 25, 1, 0)), timedelta(0))
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo("Europe/London")
        except Exception:
            self.skipTest("no tzdata")
        probe = dt(2026, 1, 1)
        while probe < dt(2028, 1, 1):
            self.assertEqual(st._uk_offset_rule(probe), probe.astimezone(zone).utcoffset(), probe)
            probe += timedelta(hours=7)


class DecideFullTests(unittest.TestCase):
    NOW = dt(2026, 11, 9, 12, 0)

    def last(self, build="4.2.0.9", finished="2026-11-09T05:00:00Z"):
        return {"schema": 1, "weixinBuild": build, "finishedAt": finished, "overall": "pass"}

    def test_force(self):
        self.assertEqual(st.decide_full(self.NOW, None, None, force=True)[:2], (True, "manual"))
        self.assertEqual(st.decide_full(self.NOW, "4.2.0.9", self.last(), force=True)[:2], (True, "manual"))

    def test_unknown_build_never_runs(self):
        self.assertFalse(st.decide_full(self.NOW, None, self.last())[0])

    def test_no_previous_is_build_change(self):
        self.assertEqual(st.decide_full(self.NOW, "4.2.0.9", None)[:2], (True, "build_change"))
        self.assertEqual(st.decide_full(self.NOW, "4.2.0.9", {"schema": 0})[:2], (True, "build_change"))

    def test_build_changed(self):
        run, trigger, reason = st.decide_full(self.NOW, "4.2.1.0", self.last())
        self.assertEqual((run, trigger), (True, "build_change"))
        self.assertIn("4.2.0.9 -> 4.2.1.0", reason)

    def test_same_build_after_boundary_is_idle(self):
        self.assertEqual(st.decide_full(self.NOW, "4.2.0.9", self.last())[:2], (False, None))

    def test_daily_after_0430_london(self):
        last = self.last(finished="2026-11-08T05:00:00Z")
        self.assertEqual(st.decide_full(dt(2026, 11, 9, 4, 20), "4.2.0.9", last)[:2], (False, None))
        self.assertEqual(st.decide_full(dt(2026, 11, 9, 4, 31), "4.2.0.9", last)[:2], (True, "daily"))
        # a missed 04:30 (machine off) is caught up later the same day
        self.assertEqual(st.decide_full(dt(2026, 11, 9, 18, 0), "4.2.0.9", last)[:2], (True, "daily"))

    def test_unfinished_run_counts_as_daily(self):
        self.assertEqual(st.decide_full(self.NOW, "4.2.0.9", self.last(finished=None))[:2], (True, "daily"))

    def test_unfinished_attempt_backs_off(self):
        attempt = {"weixinBuild": "4.2.1.0", "startedAt": "2026-11-09T11:30:00Z"}
        self.assertFalse(st.decide_full(self.NOW, "4.2.1.0", self.last(), attempt=attempt)[0])
        # after the backoff it is retried
        later = self.NOW + timedelta(minutes=61)
        self.assertTrue(st.decide_full(later, "4.2.1.0", self.last(), attempt=attempt)[0])
        # an attempt for another build does not suppress
        self.assertTrue(st.decide_full(self.NOW, "4.2.1.1", self.last(), attempt=attempt)[0])
        # an attempt that did finish (selftest.json newer) does not suppress the next day
        done = {"weixinBuild": "4.2.0.9", "startedAt": "2026-11-08T04:31:00Z"}
        last = self.last(finished="2026-11-08T04:40:00Z")
        self.assertTrue(st.decide_full(dt(2026, 11, 9, 4, 31), "4.2.0.9", last, attempt=done)[0])
        # but force always runs
        self.assertTrue(st.decide_full(self.NOW, "4.2.1.0", self.last(), True, attempt)[0])


class AggregateTests(unittest.TestCase):
    def test_all_pass(self):
        self.assertEqual(st.aggregate_overall(all_features()), "pass")

    def test_skips_do_not_count(self):
        self.assertEqual(st.aggregate_overall(all_features(send_at="skip", create_group="skip")), "pass")

    def test_noncritical_fail_is_degraded(self):
        self.assertEqual(st.aggregate_overall(all_features(pin="fail")), "degraded")
        self.assertEqual(st.aggregate_overall(all_features(send__file="fail")), "degraded")

    def test_critical_fail_is_fail(self):
        for key in st.CRITICAL_FEATURES:
            self.assertEqual(st.aggregate_overall(all_features(**{key.replace(".", "__"): "fail"})), "fail", key)

    def test_nothing_passed_is_fail(self):
        self.assertEqual(st.aggregate_overall(all_features("skip")), "fail")
        self.assertEqual(st.aggregate_overall({}), "fail")


class SummaryTests(unittest.TestCase):
    def test_push_rules(self):
        cur = {"overall": "pass", "weixinBuild": "4.2.0.9"}
        self.assertTrue(st.should_push_summary(None, cur))
        self.assertFalse(st.should_push_summary({"overall": "pass", "weixinBuild": "4.2.0.9"}, cur))
        self.assertTrue(st.should_push_summary({"overall": "degraded", "weixinBuild": "4.2.0.9"}, cur))
        self.assertTrue(st.should_push_summary({"overall": "pass", "weixinBuild": "4.1.15.13"}, cur))

    def test_line(self):
        cur = {"weixinBuild": "4.2.1.0", "overall": "degraded", "trigger": "build_change",
               "finishedAt": "2026-11-09T05:00:00Z", "features": all_features(pin="fail", send_at="skip")}
        line = st.summary_line(cur, {"overall": "pass", "weixinBuild": "4.2.0.9"})
        self.assertIn("Weixin 4.2.1.0 (was 4.2.0.9)", line)
        self.assertIn("overall=degraded (was pass)", line)
        self.assertIn("failed: pin", line)
        self.assertIn("skipped: send_at", line)
        self.assertFalse(line.startswith("/"))  # never looks like a filehelper command


class AllowlistTests(PathsMixin, unittest.TestCase):
    NOW = dt(2026, 11, 9, 5, 0)

    def read(self):
        return json.loads(st.ALLOWLIST_PATH.read_text(encoding="utf-8"))

    def test_missing_file_keeps_worker_default(self):
        changed, _ = st.update_allowlist("4.2.1.0", {"serverId": "123"}, self.NOW)
        self.assertTrue(changed)
        builds = self.read()["builds"]
        self.assertEqual(builds["4.2.0.9"]["images"], False)  # default retained
        self.assertEqual(builds["4.2.1.0"]["images"], False)
        self.assertEqual(builds["4.2.1.0"]["serverId"], "123")

    def test_existing_entry_untouched(self):
        st.ALLOWLIST_PATH.parent.mkdir(parents=True)
        st.ALLOWLIST_PATH.write_text(json.dumps({"builds": {"4.2.1.0": {"images": True, "x": 1}}, "other": 2}))
        changed, detail = st.update_allowlist("4.2.1.0", {}, self.NOW)
        self.assertFalse(changed)
        self.assertIn("already", detail)
        self.assertEqual(self.read(), {"builds": {"4.2.1.0": {"images": True, "x": 1}}, "other": 2})

    def test_adds_without_touching_others(self):
        st.ALLOWLIST_PATH.parent.mkdir(parents=True)
        st.ALLOWLIST_PATH.write_text(json.dumps({"builds": {"4.2.0.9": {"images": True}}, "note": "keep"}))
        self.assertTrue(st.update_allowlist("4.2.1.0", {}, self.NOW)[0])
        data = self.read()
        self.assertEqual(data["note"], "keep")
        self.assertEqual(data["builds"]["4.2.0.9"], {"images": True})
        self.assertIs(data["builds"]["4.2.1.0"]["images"], False)

    def test_corrupt_file_left_alone(self):
        st.ALLOWLIST_PATH.parent.mkdir(parents=True)
        st.ALLOWLIST_PATH.write_text("{not json")
        changed, detail = st.update_allowlist("4.2.1.0", {}, self.NOW)
        self.assertFalse(changed)
        self.assertEqual(st.ALLOWLIST_PATH.read_text(encoding="utf-8"), "{not json")
        st.ALLOWLIST_PATH.write_text(json.dumps({"x": 1}))
        self.assertFalse(st.update_allowlist("4.2.1.0", {}, self.NOW)[0])

    def test_malformed_build_refused(self):
        for bad in (None, "", "4.2", "4.2.0.9/../x", "4.2.0.9 "):
            self.assertFalse(st.update_allowlist(bad, {}, self.NOW)[0], bad)
        self.assertFalse(st.ALLOWLIST_PATH.exists())


# ---------------------------------------------------------------------------
# full run with stubbed bridge + gateway
# ---------------------------------------------------------------------------

PREFLIGHT_OK = {"ok": True, "op": "x", "stage": "done", "checks": [{"name": "a", "ok": True, "detail": ""}],
                "changed": False}


class FakeBridge:
    def __init__(self, test, overrides=None, ui_state="chat_ui", build="4.2.0.9"):
        self.test = test
        self.build = build
        self.calls = []
        self.overrides = overrides or {}
        self.ui_state = ui_state

    def run(self, op, payload=None, timeout=90):
        payload = payload or {}
        self.calls.append((op, dict(payload)))
        # SAFETY: every write-capable op must target the owner's filehelper.
        if op in ("send_file", "send_text_preflight", "send_file_dry_run"):
            if op != "send_text_preflight" or payload.get("receiver") != "group@chatroom":
                self.test.assertEqual(payload.get("receiver"), "filehelper", (op, payload))
        if op == "send_file":
            self.test.assertTrue(payload.get("selfTest"))
            self.test.assertEqual(payload.get("expectedWxid"), OWNER)
        if op in ("send_file", "send_file_dry_run"):
            path = Path(payload["path"])
            self.test.assertTrue(path.is_file())
            self.test.assertEqual(path.parent.parent, st.SELFTEST_UPLOAD_DIR.resolve())
            self.test.assertEqual(path.name, f"selftest-{self.build}.txt")
        key = op if op != "agentx_preflight" else f"agentx_preflight:{payload.get('op')}"
        if key in self.overrides:
            value = self.overrides[key]
            return value(payload) if callable(value) else value
        return st.BridgeResult(ok=True, data=self.default(op, payload), error=None, stage=None)

    def default(self, op, payload):
        if op == "probe":
            return {"processRunning": True, "nativeSession": {"state": self.ui_state, "detectionBackend": "uia"}}
        if op == "self":
            return {"username": OWNER}
        if op in ("contacts", "chats"):
            return [{"username": "filehelper"}]
        if op in ("history_page", "attachments", "media"):
            return {"data": [{"a": 1}], "count": 1}
        if op == "agentx_search_status":
            return {"state": "ready", "ready": True, "stale": False}
        if op == "agentx_events":
            return {"data": [], "coverage": "agentx-events-ledger"}
        if op == "key_selfcheck":
            return {"ok": True, "checked": 9, "mismatched": [], "unverifiable": [], "detail": ""}
        if op in ("send_text_preflight", "agentx_preflight", "create_group_preflight"):
            return dict(PREFLIGHT_OK)
        if op == "send_file_dry_run":
            return {"dryRun": True, "verified": False}
        if op == "send_file":
            return {"verified": True, "baselineSeq": 5, "weixinBuild": self.build,
                    "readback": {"verified": True, "serverId": "999"}}
        raise AssertionError(f"unexpected op {op}")

    def ops(self):
        return [c[0] for c in self.calls]


class FakeGateway:
    def __init__(self, status="verified"):
        self.sent = []
        self.status = status

    def send_filehelper_text(self, text, key, **kwargs):
        self.sent.append((text, key))
        assert st.KEY_RE.fullmatch(key), key
        return {"httpStatus": 202, "status": self.status, "verified": self.status == "verified"}


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


class RunnerTests(PathsMixin, unittest.TestCase):
    def make(self, bridge=None, gateway=None, config=None, build="4.2.0.9", now=dt(2026, 11, 9, 5, 0), **kw):
        cfg = st.load_config(Path("/nonexistent"))
        if config:
            cfg["safeTargets"].update(config)
        self.bridge = bridge or FakeBridge(self)
        self.gateway = gateway or FakeGateway()
        kw.setdefault("idle_reader", lambda: 9999.0)  # owner away unless a test says otherwise
        return st.SelfTest(self.bridge, self.gateway, config=cfg, clock=Clock(now),
                           build_reader=lambda: build, **kw)

    def state(self):
        return json.loads(st.SELFTEST_PATH.read_text(encoding="utf-8"))

    def test_full_run_all_pass(self):
        check = self.make().run()
        self.assertEqual(check["decision"], "full")
        self.assertEqual(check["trigger"], "build_change")
        state = self.state()
        self.assertEqual(state["schema"], 1)
        self.assertEqual(state["weixinBuild"], "4.2.0.9")
        self.assertEqual(state["overall"], "pass")
        self.assertEqual(set(state["features"]), set(st.FEATURES))
        for key in ("send.group_preflight", "send_at", "create_group"):
            self.assertEqual(state["features"][key]["status"], "skip", key)
        others = {k: v["status"] for k, v in state["features"].items()
                  if k not in ("send.group_preflight", "send_at", "create_group")}
        self.assertEqual(set(others.values()), {"pass"}, others)
        # exactly one send_file; preflight targets as specified
        self.assertEqual(self.bridge.ops().count("send_file"), 1)
        pre = {c[1]["op"]: c[1]["target"] for c in self.bridge.calls if c[0] == "agentx_preflight"}
        self.assertEqual(pre, {"pin": "filehelper", "mute": "filehelper", "remark": None, "labels": None,
                               "phone": None, "create_label": None, "official_star": None})
        self.assertNotIn("create_group_preflight", self.bridge.ops())
        # text round trip + summary (first run) -> two filehelper texts
        self.assertEqual(len(self.gateway.sent), 2)
        self.assertRegex(self.gateway.sent[0][0], r"^selftest 4\.2\.0\.9 2026-11-09T05:00:\d\dZ [0-9a-f]{12}$")
        self.assertTrue(self.gateway.sent[1][0].startswith("[selftest] Weixin 4.2.0.9"))
        self.assertTrue(state["summaryPush"]["pushed"])
        # 4.2.0.9 is already in the worker default -> allowlist untouched
        self.assertFalse(st.ALLOWLIST_PATH.exists())
        self.assertFalse(state["allowlist"]["changed"])
        # staged file removed, archive written
        self.assertEqual(list(st.SELFTEST_UPLOAD_DIR.iterdir()), [])
        self.assertEqual(len(list((st.STATE_DIR / "selftest" / "4.2.0.9").glob("*.json"))), 1)

    def test_new_build_is_allowlisted_after_round_trip(self):
        bridge = FakeBridge(self, build="4.2.1.0")  # staged file name follows the build
        self.make(bridge=bridge, build="4.2.1.0").run()
        allow = json.loads(st.ALLOWLIST_PATH.read_text(encoding="utf-8"))
        self.assertEqual(allow["builds"]["4.2.1.0"]["images"], False)
        self.assertEqual(allow["builds"]["4.2.1.0"]["serverId"], "999")
        self.assertTrue(self.state()["allowlist"]["changed"])

    def test_failed_round_trip_never_allowlists(self):
        bridge = FakeBridge(self, build="4.2.1.0", overrides={"send_file": st.BridgeResult(
            ok=False, data={"stage": "dialog", "dispatchAttempted": False}, error="no dialog", stage="dialog")})
        self.make(bridge=bridge, build="4.2.1.0").run()
        self.assertFalse(st.ALLOWLIST_PATH.exists())
        state = self.state()
        self.assertEqual(state["features"]["send.file"]["status"], "fail")
        self.assertEqual(state["overall"], "degraded")
        self.assertEqual(bridge.ops().count("send_file"), 1)

    def test_unconfirmed_dispatch_late_readback_no_resend(self):
        bridge = FakeBridge(self, overrides={
            "send_file": st.BridgeResult(ok=True, data={"verified": False, "baselineSeq": 7,
                                                        "readback": {"verified": False}}, error=None, stage=None),
            "file_send_readback": st.BridgeResult(ok=True, data={"verified": True, "serverId": "42"},
                                                  error=None, stage=None)})
        self.make(bridge=bridge).run()
        self.assertEqual(bridge.ops().count("send_file"), 1)
        late = [c[1] for c in bridge.calls if c[0] == "file_send_readback"][0]
        self.assertEqual((late["receiver"], late["baselineSeq"]), ("filehelper", 7))
        self.assertEqual(self.state()["features"]["send.file"]["status"], "pass")

    def test_writes_paused_skips_writes_and_summary(self):
        st.WRITES_PAUSED_PATH.write_text(json.dumps({"reason": "maintenance"}))
        self.make().run()
        state = self.state()
        for key in ("send.text", "send.file"):
            self.assertEqual(state["features"][key]["status"], "skip")
            self.assertIn("maintenance", state["features"][key]["detail"])
        self.assertEqual(self.gateway.sent, [])
        self.assertNotIn("send_file", self.bridge.ops())
        self.assertEqual(state["overall"], "pass")
        self.assertFalse(state["summaryPush"]["pushed"])

    def test_master_switch_off_sends_nothing(self):
        # off, quoted or broken: writes are on by default, anything but a missing
        # key or JSON true keeps the self-test from sending
        for text in ('{"allowLegacyUiWrites": false}', '{"allowLegacyUiWrites": "true"}', "{broken"):
            with self.subTest(config=text):
                for path in (st.SELFTEST_PATH, st.ATTEMPT_PATH, st.GATEWAY_CONFIG_PATH):
                    path.unlink(missing_ok=True)
                if text is not None:
                    st.GATEWAY_CONFIG_PATH.write_text(text, encoding="utf-8")
                self.make().run(force=True)
                state = self.state()
                self.assertEqual(self.gateway.sent, [])
                self.assertNotIn("send_file", self.bridge.ops())
                for key in ("send.text", "send.file"):
                    self.assertEqual(state["features"][key]["status"], "skip")
                    self.assertIn("allowLegacyUiWrites", state["features"][key]["detail"])
                self.assertEqual(state["writesSkipped"]["kind"], "switch_off")
                self.assertFalse(state["summaryPush"]["pushed"])

    def test_no_writes_flag(self):
        self.make(no_writes=True).run(force=True)
        self.assertEqual(self.gateway.sent, [])
        self.assertNotIn("send_file", self.bridge.ops())
        self.assertEqual(self.state()["trigger"], "manual")

    def test_unsafe_preflight_aborts_rest(self):
        bridge = FakeBridge(self, overrides={"agentx_preflight:mute": st.BridgeResult(
            ok=True, data={"ok": False, "op": "mute", "stage": "unsafe_state", "checks": [], "changed": False},
            error=None, stage=None)})
        self.make(bridge=bridge, config={"send_at": "123@chatroom"}).run()
        state = self.state()
        self.assertEqual(state["features"]["pin"]["status"], "pass")
        self.assertEqual(state["features"]["mute"]["status"], "fail")
        for key in ("remark", "labels", "phone", "create_label", "official_star", "send_at",
                    "send.text", "send.file"):
            self.assertEqual(state["features"][key]["status"], "skip", key)
        ops = [c[1].get("op") for c in bridge.calls if c[0] == "agentx_preflight"]
        self.assertEqual(ops, ["pin", "mute"])
        self.assertNotIn("send_file", bridge.ops())
        # review fix: no summary either -- nothing is sent after an unsafe UI state
        self.assertEqual(self.gateway.sent, [])
        self.assertEqual(state["overall"], "fail")
        self.assertEqual(state["unsafeUi"], "agentx_preflight mute")
        self.assertFalse(state["summaryPush"]["pushed"])
        self.assertIsNone(state["lastPushed"])

    def test_changed_true_is_unsafe(self):
        verdict = st._preflight_verdict(st.BridgeResult(ok=True, data=dict(PREFLIGHT_OK, changed=True)))
        self.assertEqual((verdict[0], verdict[2]), ("fail", True))

    def test_unsupported_op_is_skip(self):
        unsupported = st.BridgeResult(ok=False, data={}, error="ValueError: Unsupported operation: x", stage=None)
        bridge = FakeBridge(self, overrides={"key_selfcheck": unsupported, "agentx_preflight:phone": unsupported})
        self.make(bridge=bridge).run()
        state = self.state()
        self.assertEqual(state["features"]["db.keys"]["status"], "skip")
        self.assertEqual(state["features"]["phone"]["status"], "skip")
        self.assertEqual(state["overall"], "pass")

    def test_configured_optional_targets(self):
        self.make(config={"group_text": "group@chatroom", "send_at": "group@chatroom",
                          "create_group_member": "wxid_safe"}).run()
        calls = self.bridge.calls
        self.assertIn(("send_text_preflight", {"receiver": "group@chatroom"}), calls)
        self.assertIn(("agentx_preflight", {"op": "send_at", "target": "group@chatroom"}), calls)
        self.assertIn(("create_group_preflight", {"memberWxid": "wxid_safe"}), calls)
        state = self.state()
        for key in ("send.group_preflight", "send_at", "create_group"):
            self.assertEqual(state["features"][key]["status"], "pass")

    def test_wrong_account_blocks_writes(self):
        st.GATEWAY_CONFIG_PATH.write_text(json.dumps({"allowLegacyUiWrites": True, "ownerWxid": OWNER}), encoding="utf-8")
        bridge = FakeBridge(self, overrides={"self": st.BridgeResult(ok=True, data={"username": "wxid_other"})})
        self.make(bridge=bridge).run()
        state = self.state()
        self.assertEqual(state["features"]["reads.contacts"]["status"], "fail")
        self.assertEqual(state["features"]["send.text"]["status"], "skip")
        self.assertNotIn("send_file", bridge.ops())
        self.assertNotIn("send_file_dry_run", bridge.ops())
        self.assertEqual(state["overall"], "fail")

    def test_text_not_verified_is_critical_fail(self):
        self.make(gateway=FakeGateway(status="indeterminate")).run()
        state = self.state()
        self.assertEqual(state["features"]["send.text"]["status"], "fail")
        self.assertEqual(state["overall"], "fail")

    def test_cheap_idle_when_already_tested(self):
        self.make().run()
        sent_before = len(self.gateway.sent)
        bridge = FakeBridge(self)
        check = self.make(bridge=bridge, gateway=self.gateway, now=dt(2026, 11, 9, 9, 0)).run()
        self.assertEqual(check["decision"], "idle")
        self.assertEqual(bridge.ops(), ["probe"])
        self.assertEqual(len(self.gateway.sent), sent_before)
        last = json.loads(st.LAST_CHECK_PATH.read_text(encoding="utf-8"))
        self.assertEqual(last["decision"], "idle")

    def test_daily_rerun_same_overall_no_summary(self):
        self.make().run()
        gateway = FakeGateway()
        check = self.make(gateway=gateway, now=dt(2026, 11, 10, 4, 45)).run()
        self.assertEqual(check["trigger"], "daily")
        self.assertEqual(len(gateway.sent), 1)  # the text round trip only, no summary
        self.assertNotIn("summaryPush", self.state())

    def test_deferred_when_ui_not_ready(self):
        bridge = FakeBridge(self, ui_state="awaiting_scan")
        check = self.make(bridge=bridge).run()
        self.assertEqual(check["decision"], "deferred")
        self.assertEqual(bridge.ops(), ["probe"])
        self.assertFalse(st.SELFTEST_PATH.exists())
        self.assertFalse(st.ATTEMPT_PATH.exists())

    def test_forced_without_ui_marks_ui_fail_and_no_writes(self):
        bridge = FakeBridge(self, ui_state="awaiting_scan")
        self.make(bridge=bridge).run(force=True)
        state = self.state()
        self.assertEqual(state["features"]["ui.attach"]["status"], "fail")
        self.assertEqual(state["features"]["send.text"]["status"], "fail")
        self.assertNotIn("send_text_preflight", bridge.ops())
        self.assertNotIn("send_file", bridge.ops())
        self.assertEqual(self.gateway.sent, [])  # no summary without an attached UI
        self.assertIn("UI not attached", state["summaryPush"]["reason"])

    def test_crash_mid_run_backs_off(self):
        bridge = FakeBridge(self, overrides={"history_page": lambda p: (_ for _ in ()).throw(RuntimeError("boom"))})
        with self.assertRaises(RuntimeError):
            self.make(bridge=bridge).run()
        self.assertTrue(st.ATTEMPT_PATH.exists())
        bridge2 = FakeBridge(self)
        check = self.make(bridge=bridge2, now=dt(2026, 11, 9, 5, 15)).run()
        self.assertEqual(check["decision"], "idle")
        self.assertIn("backing off", check["reason"])

    def test_config_cannot_redirect_gateway_or_owner(self):
        st.CONFIG_PATH.write_text(json.dumps({"gatewayUrl": "http://evil:1", "ownerWxid": "wxid_x",
                                              "safeTargets": {"send_at": "a@chatroom", "bogus": 1}}))
        cfg = st.load_config(st.CONFIG_PATH)
        self.assertEqual(cfg["gatewayUrl"], st.GATEWAY_URL)
        self.assertEqual(cfg["ownerWxid"], "")  # gateway names no owner: the logged-in account is
        self.assertEqual(cfg["safeTargets"]["send_at"], "a@chatroom")
        self.assertNotIn("bogus", cfg["safeTargets"])
        # the owner is whoever the gateway's own config.json names
        for config in ({"ownerWxid": "wxid_top", "agentxAdmin": {"ownerWxid": "wxid_nested"}},
                       {"agentxAdmin": {"ownerWxid": "wxid_top"}}):
            st.GATEWAY_CONFIG_PATH.write_text(json.dumps(config), encoding="utf-8")
            self.assertEqual(st.load_config(st.CONFIG_PATH)["ownerWxid"], "wxid_top")

    def test_run_lock_single_instance(self):
        with st.run_lock() as first:
            self.assertTrue(first)
            with st.run_lock() as second:
                self.assertFalse(second)


# ---------------------------------------------------------------------------
# review fixes 2026-11-09
# ---------------------------------------------------------------------------

def preflight_ok():
    return st.BridgeResult(ok=True, data=dict(PREFLIGHT_OK), error=None, stage=None)


# P8 agentx_ui._preflight_send_at result for a configured group (real shape)
SEND_AT_REAL = {
    "ok": False, "op": "send_at", "stage": "requires_typing", "target": "123@chatroom",
    "checks": [{"name": "uiaAttach", "ok": True, "detail": ""},
               {"name": "restorePlan", "ok": True, "detail": ""},
               {"name": "groupInput", "ok": True, "detail": ""},
               {"name": "draftEmpty", "ok": True, "detail": ""},
               {"name": "mentionPicker", "ok": False, "detail": "the @ member picker only appears after '@'"},
               {"name": "noOwnMessage", "ok": True, "detail": ""}],
    "changed": False, "error": "the @ member picker only appears after '@' is typed",
}


class PreflightVerdictTests(unittest.TestCase):
    def verdict(self, **kw):
        return st._preflight_verdict(st.BridgeResult(**kw))

    def test_worker_death_is_unsafe(self):
        for stage, dispatched in (("worker_timeout", None), ("worker_result", None), (None, None)):
            status, _, unsafe = self.verdict(ok=False, data=None, error="x", stage=stage,
                                             dispatchAttempted=dispatched)
            self.assertEqual((status, unsafe), ("fail", True), stage)

    def test_untouched_failures_are_safe(self):
        for stage in ("bridge_lock", "validation", "worker_start", "not_available"):
            self.assertEqual(self.verdict(ok=False, data={}, error="x", stage=stage)[::2], ("fail", False), stage)
        # any stage with dispatchAttempted False
        self.assertFalse(self.verdict(ok=False, data={}, error="x", stage="ui", dispatchAttempted=False)[2])
        self.assertEqual(self.verdict(ok=False, data={}, error="x", stage="run_deadline")[::2], ("skip", False))

    def test_send_at_requires_typing_is_pass(self):
        status, detail, unsafe = self.verdict(ok=True, data=dict(SEND_AT_REAL))
        self.assertEqual((status, unsafe), ("pass", False))
        self.assertIn("requires typing", detail)

    def test_send_at_requires_typing_with_other_failure_is_fail(self):
        data = json.loads(json.dumps(SEND_AT_REAL))
        data["checks"][3]["ok"] = False  # draftEmpty
        self.assertEqual(self.verdict(ok=True, data=data)[0], "fail")
        # no group given: only the mentionPicker check -> nothing proven
        bare = {"ok": False, "op": "send_at", "stage": "requires_typing", "changed": False,
                "checks": [{"name": "mentionPicker", "ok": False, "detail": ""}]}
        self.assertEqual(self.verdict(ok=True, data=bare)[0], "fail")

    def test_unsafe_overall_is_fail(self):
        self.assertEqual(st.aggregate_overall(all_features(), "agentx_preflight pin"), "fail")


class ReviewFixRunnerTests(PathsMixin, unittest.TestCase):
    make = RunnerTests.make
    state = RunnerTests.state

    def assert_ui_aborted_after(self, bridge, last_op):
        state = self.state()
        ops = [c[1].get("op") for c in bridge.calls if c[0] == "agentx_preflight"]
        self.assertEqual(ops[-1], last_op)
        for key in ("labels", "phone", "create_label", "official_star", "send.text", "send.file"):
            self.assertEqual(state["features"][key]["status"], "skip", key)
            self.assertIn("unsafe", state["features"][key]["detail"], key)
        self.assertNotIn("send_file", bridge.ops())
        self.assertEqual(self.gateway.sent, [])
        self.assertEqual(state["overall"], "fail")
        self.assertEqual(state["writesSkipped"]["kind"], "unsafe")

    def test_worker_timeout_aborts_ui_and_writes(self):
        bridge = FakeBridge(self, overrides={"agentx_preflight:remark": st.BridgeResult(
            ok=False, data=None, error="worker timed out after 150s", stage="worker_timeout",
            dispatchAttempted=None)})
        self.make(bridge=bridge).run()
        self.assert_ui_aborted_after(bridge, "remark")

    def test_no_result_line_aborts_ui_and_writes(self):
        bridge = FakeBridge(self, overrides={"agentx_preflight:remark": st.BridgeResult(
            ok=False, data=None, error="no result (exit=1)", stage="worker_result", dispatchAttempted=None)})
        self.make(bridge=bridge).run()
        self.assert_ui_aborted_after(bridge, "remark")

    def test_exception_without_data_aborts_ui_and_writes(self):
        bridge = FakeBridge(self, overrides={"agentx_preflight:remark": st.BridgeResult(
            ok=False, data={}, error="RuntimeError: boom", stage=None, dispatchAttempted=None)})
        self.make(bridge=bridge).run()
        self.assert_ui_aborted_after(bridge, "remark")

    def test_dry_run_worker_death_aborts_ui_and_writes(self):
        bridge = FakeBridge(self, overrides={"send_file_dry_run": st.BridgeResult(
            ok=False, data=None, error="worker timed out after 150s", stage="worker_timeout",
            dispatchAttempted=None)})
        self.make(bridge=bridge).run()
        state = self.state()
        self.assertNotIn("agentx_preflight", bridge.ops())
        self.assertEqual(state["unsafeUi"], "send_file_dry_run")
        self.assertEqual(self.gateway.sent, [])
        self.assertEqual(state["overall"], "fail")

    def test_bridge_lock_failure_does_not_abort(self):
        bridge = FakeBridge(self, overrides={"agentx_preflight:remark": st.BridgeResult(
            ok=False, data={"stage": "bridge_lock", "dispatchAttempted": False}, error="TimeoutError",
            stage="bridge_lock", dispatchAttempted=False)})
        self.make(bridge=bridge).run()
        state = self.state()
        self.assertEqual(state["features"]["remark"]["status"], "fail")
        self.assertEqual(state["features"]["labels"]["status"], "pass")
        self.assertEqual(state["features"]["send.file"]["status"], "pass")
        self.assertIsNone(state["unsafeUi"])

    def test_send_at_real_shape_passes(self):
        bridge = FakeBridge(self, overrides={"agentx_preflight:send_at": st.BridgeResult(
            ok=True, data=dict(SEND_AT_REAL), error=None, stage=None)})
        self.make(bridge=bridge, config={"send_at": "123@chatroom"}).run()
        state = self.state()
        self.assertEqual(state["features"]["send_at"]["status"], "pass")
        self.assertEqual(state["overall"], "pass")

    def test_run_deadline_skips_rest_and_still_writes_state(self):
        bridge = FakeBridge(self)
        tester = self.make(bridge=bridge)

        def slow_history(payload):
            tester.clock.now += timedelta(minutes=21)  # a very slow read
            return st.BridgeResult(ok=True, data={"data": [{"a": 1}]}, error=None, stage=None)
        bridge.overrides["history_page"] = slow_history
        tester.run()
        state = self.state()
        ops = bridge.ops()
        self.assertEqual(ops[-1], "history_page")  # nothing started after the budget ran out
        self.assertNotIn("send_file", ops)
        # no text write; only the (first-run) summary, which is bounded and allowed
        self.assertEqual(len(self.gateway.sent), 1)
        self.assertTrue(self.gateway.sent[0][0].startswith("[selftest]"))
        self.assertEqual(state["overall"], "degraded")
        for key in ("reads.search", "db.keys", "ui.navigate", "pin", "send.file"):
            self.assertEqual(state["features"][key]["status"], "skip", key)
        self.assertEqual(state["features"]["send.text"]["status"], "skip")
        self.assertIn("deadline", state["features"]["send.text"]["detail"])
        self.assertEqual(state["deadline"]["firstSkipped"], "agentx_search_status")
        self.assertIsNone(state["unsafeUi"])

    def test_writes_recorded_before_dispatch_and_not_repeated(self):
        seen = {}

        class RecordingGateway(FakeGateway):
            def send_filehelper_text(gw, text, key, **kw):
                seen.setdefault("attempt", json.loads(st.ATTEMPT_PATH.read_text(encoding="utf-8")))
                return FakeGateway.send_filehelper_text(gw, text, key, **kw)
        self.make(gateway=RecordingGateway()).run()
        self.assertIn("text", seen["attempt"]["writes"])
        # a killed run of 4.2.1.0 at 05:00 that had sent the text; retried after the backoff
        st.SELFTEST_PATH.write_text(json.dumps({"schema": 1, "weixinBuild": "4.2.0.9",
                                                "exeFileVersion": "4.2.0.9",
                                                "finishedAt": "2026-11-09T04:59:00Z", "overall": "pass"}))
        st.ATTEMPT_PATH.write_text(json.dumps({"weixinBuild": "4.2.1.0", "startedAt": "2026-11-09T05:00:00Z",
                                               "writes": {"text": "2026-11-09T05:03:00Z"}}))
        bridge = FakeBridge(self, build="4.2.1.0")
        gateway = FakeGateway()
        check = self.make(bridge=bridge, gateway=gateway, build="4.2.1.0", now=dt(2026, 11, 9, 6, 45)).run()
        self.assertEqual(check["decision"], "full")
        state = self.state()
        self.assertEqual(state["features"]["send.text"]["status"], "skip")
        self.assertIn("already sent", state["features"]["send.text"]["detail"])
        self.assertEqual(bridge.ops().count("send_file"), 1)
        self.assertFalse(any(t.startswith("selftest 4.2.1.0") for t, _ in gateway.sent))

    def test_carried_writes_rules(self):
        now = dt(2026, 11, 9, 12, 0)
        att = {"weixinBuild": "4.2.0.9", "startedAt": "2026-11-09T10:00:00Z", "writes": {"text": "t", "x": 1}}
        self.assertEqual(st.carried_writes(att, None, "4.2.0.9", now), {"text": "t"})
        self.assertEqual(st.carried_writes(att, None, "4.2.0.9", now, force=True), {})
        self.assertEqual(st.carried_writes(att, None, "4.2.1.0", now), {})
        self.assertEqual(st.carried_writes(att, {"finishedAt": "2026-11-09T10:10:00Z"}, "4.2.0.9", now), {})
        old = dict(att, startedAt="2026-11-09T04:00:00Z")  # before today's 04:30
        self.assertEqual(st.carried_writes(old, None, "4.2.0.9", now), {})

    def test_build_changed_during_run_not_allowlisted(self):
        bridge = FakeBridge(self, build="4.2.1.0")
        real_default = bridge.default

        def default(op, payload):
            data = real_default(op, payload)
            if op == "send_file":
                data["weixinBuild"] = "4.2.1.1"
            return data
        bridge.default = default
        self.make(bridge=bridge, build="4.2.1.0").run()
        self.assertFalse(st.ALLOWLIST_PATH.exists())
        state = self.state()
        self.assertEqual(state["features"]["send.file"]["status"], "pass")
        self.assertFalse(state["allowlist"]["changed"])
        self.assertIn("build changed during run", state["allowlist"]["detail"])

    def test_dll_build_is_reported_exe_build_is_key(self):
        tester = self.make(build="4.2.1.0", bridge=FakeBridge(self, build="4.2.1.0"))
        tester.dll_build_reader = lambda: "4.2.1.7"
        tester.run()
        state = self.state()
        self.assertEqual((state["weixinBuild"], state["exeFileVersion"]), ("4.2.1.7", "4.2.1.0"))
        self.assertIn("4.2.1.0", json.loads(st.ALLOWLIST_PATH.read_text(encoding="utf-8"))["builds"])
        # the next cheap check compares like with like: idle, not an endless build_change
        bridge = FakeBridge(self, build="4.2.1.0")
        again = self.make(bridge=bridge, build="4.2.1.0", now=dt(2026, 11, 9, 9, 0))
        again.dll_build_reader = lambda: "4.2.1.7"
        self.assertEqual(again.run()["decision"], "idle")

    def test_read_dll_build_file(self):
        self.assertIsNone(st.read_dll_build())
        st.BUILD_STATE_PATH.write_text(json.dumps({"build": "4.2.0.9", "exeFileVersion": "4.2.0.10"}))
        self.assertEqual(st.read_dll_build(), "4.2.0.9")
        st.BUILD_STATE_PATH.write_text(json.dumps({"build": "../x"}))
        self.assertIsNone(st.read_dll_build())

    def test_suppressed_summary_is_sent_later(self):
        st.WRITES_PAUSED_PATH.write_text("{}")
        self.make().run()  # first run: summary suppressed by the kill switch
        self.assertEqual(self.gateway.sent, [])
        self.assertIsNone(self.state()["lastPushed"])
        st.WRITES_PAUSED_PATH.unlink()
        gateway = FakeGateway()
        self.make(gateway=gateway, now=dt(2026, 11, 10, 4, 45)).run()  # daily, same overall
        self.assertTrue(gateway.sent[-1][0].startswith("[selftest] Weixin 4.2.0.9"))
        last = self.state()["lastPushed"]
        self.assertEqual((last["overall"], last["weixinBuild"]), ("pass", "4.2.0.9"))

    def test_legacy_state_without_last_pushed(self):
        self.assertEqual(st.push_baseline({"overall": "pass", "weixinBuild": "4.2.0.9"}),
                         {"overall": "pass", "weixinBuild": "4.2.0.9"})
        self.assertIsNone(st.push_baseline({"overall": "pass", "lastPushed": None}))
        self.assertIsNone(st.push_baseline(None))

    def test_refused_summary_is_not_pushed(self):
        self.make(gateway=FakeGateway(status=None)).run()
        # FakeGateway answers 202 -> accepted; a 423 refusal is not
        tester = self.make()
        tester.gateway.send_filehelper_text = lambda *a, **k: {"httpStatus": 423, "error": "paused"}
        push = tester._push_summary({"weixinBuild": "4.2.0.9", "overall": "pass", "features": {}}, None, "r")
        self.assertFalse(push["pushed"])

    def test_paused_build_change_is_retried_when_writes_resume(self):
        st.WRITES_PAUSED_PATH.write_text("{}")
        self.make(bridge=FakeBridge(self, build="4.2.1.0"), build="4.2.1.0").run()
        self.assertEqual(self.state()["writesSkipped"]["kind"], "paused")
        # still paused 15 min later: idle
        check = self.make(bridge=FakeBridge(self, build="4.2.1.0"), build="4.2.1.0",
                          now=dt(2026, 11, 9, 5, 15)).run()
        self.assertEqual(check["decision"], "idle")
        st.WRITES_PAUSED_PATH.unlink()
        bridge = FakeBridge(self, build="4.2.1.0")
        check = self.make(bridge=bridge, build="4.2.1.0", now=dt(2026, 11, 9, 5, 30)).run()
        self.assertEqual((check["decision"], check["trigger"]), ("full", "build_change"))
        self.assertIn("4.2.1.0", json.loads(st.ALLOWLIST_PATH.read_text(encoding="utf-8"))["builds"])
        self.assertIsNone(self.state()["writesSkipped"])
        # allowlisted now -> no further retries
        self.assertEqual(self.make(bridge=FakeBridge(self, build="4.2.1.0"), build="4.2.1.0",
                                   now=dt(2026, 11, 9, 6, 0)).run()["decision"], "idle")

    def test_retry_writes_decision_rules(self):
        now = dt(2026, 11, 9, 12, 0)
        last = {"schema": 1, "weixinBuild": "4.2.1.0", "finishedAt": "2026-11-09T05:00:00Z",
                "writesSkipped": {"kind": "no_writes"}}
        self.assertEqual(st.decide_full(now, "4.2.1.0", last, writes_possible=True, allowlisted=False)[:2],
                         (True, "build_change"))
        self.assertFalse(st.decide_full(now, "4.2.1.0", last, writes_possible=True, allowlisted=True)[0])
        self.assertFalse(st.decide_full(now, "4.2.1.0", last, writes_possible=False, allowlisted=False)[0])
        self.assertFalse(st.decide_full(now, "4.2.1.0", last)[0])  # default: no retry
        unsafe = dict(last, writesSkipped={"kind": "unsafe"})
        self.assertFalse(st.decide_full(now, "4.2.1.0", unsafe, writes_possible=True, allowlisted=False)[0])


class GatewayClientTests(unittest.TestCase):
    def test_request_shape_and_poll(self):
        client = st.GatewayClient()
        seen = []
        replies = [(202, {"status": "pending"}), (200, {"status": "pending"}),
                   (200, {"status": "verified", "detail": {"verified": True}})]

        def fake(method, path, body=None, headers=None, timeout=30.0):
            seen.append((method, path, body, headers))
            return replies.pop(0)
        client._request = fake
        result = client.send_filehelper_text("selftest x", "selftest-abcdef0123456789", poll_interval=0)
        self.assertEqual(result["status"], "verified")
        method, path, body, headers = seen[0]
        self.assertEqual((method, path), ("POST", "/v1/messages/text"))
        self.assertEqual(body, {"receiver": "filehelper", "text": "selftest x"})
        import hashlib
        self.assertEqual(headers["X-Text-SHA256"], hashlib.sha256(b"selftest x").hexdigest())
        self.assertEqual(headers["Idempotency-Key"], "selftest-abcdef0123456789")  # gitleaks:allow
        self.assertEqual(seen[1][:2], ("GET", "/v1/outbound?key=selftest-abcdef0123456789"))  # gitleaks:allow

    def test_rejected_no_poll(self):
        client = st.GatewayClient()
        calls = []
        client._request = lambda *a, **k: calls.append(a) or (423, {"error": "paused"})
        result = client.send_filehelper_text("t", "selftest-abcdef0123456789", poll_interval=0)
        self.assertEqual(result["httpStatus"], 423)
        self.assertEqual(len(calls), 1)


class SubprocessBridgeTests(unittest.TestCase):
    """The worker stdout protocol, against a fake bridge_worker.py."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.worker = Path(self.tmp.name) / "fake_worker.py"
        self.counter = Path(self.tmp.name) / "count"
        self.worker.write_text(
            "import json, sys, pathlib\n"
            f"c = pathlib.Path({str(self.counter)!r})\n"
            "n = int(c.read_text()) + 1 if c.exists() else 1\n"
            "c.write_text(str(n))\n"
            "op = sys.argv[1]; payload = json.loads(sys.stdin.read() or '{}')\n"
            "print('noise line')\n"
            "if op == 'locked' and n == 1:\n"
            "    r = {'ok': False, 'error': 'TimeoutError: lock', 'data': {'operation': op, 'stage': 'bridge_lock',"
            " 'dispatchAttempted': False}}\n"
            "elif op == 'refuse':\n"
            "    r = {'ok': False, 'error': 'SendOperationError: x', 'data': {'stage': 'validation',"
            " 'dispatchAttempted': False}}\n"
            "elif op == 'silent':\n"
            "    sys.exit(3)\n"
            "else:\n"
            "    r = {'ok': True, 'data': {'op': op, 'payload': payload, 'n': n}}\n"
            "print('__WECHAT_GATEWAY_RESULT__=' + json.dumps(r))\n", encoding="utf-8")
        self.bridge = st.SubprocessBridge(python=sys.executable, worker=self.worker)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ok(self):
        res = self.bridge.run("self", {"a": "测试"}, timeout=300)
        self.assertTrue(res.ok)
        self.assertEqual(res.data["payload"], {"a": "测试"})

    def test_refusal_keeps_stage(self):
        res = self.bridge.run("refuse", {}, timeout=300)
        self.assertFalse(res.ok)
        self.assertEqual((res["stage"], res["dispatchAttempted"]), ("validation", False))

    def test_no_result_line(self):
        res = self.bridge.run("silent", {}, timeout=300)
        self.assertEqual(res["stage"], "worker_result")

    def test_bridge_lock_retried_once(self):
        saved = st.time.sleep
        st.time.sleep = lambda s: None
        try:
            res = self.bridge.run("locked", {}, timeout=300)
        finally:
            st.time.sleep = saved
        self.assertTrue(res.ok)
        self.assertEqual(res.data["n"], 2)


if __name__ == "__main__":
    unittest.main()


class IntegrationFixTests(unittest.TestCase):
    """B2/B3 from INTEGRATION.md (2026-11-09)."""

    def verdict(self, **data):
        return st._preflight_verdict(st.BridgeResult(ok=True, data=data, error=None, stage=None))

    def test_partial_with_all_checks_ok_is_skip(self):
        status, detail, unsafe = self.verdict(ok=False, op="remark", stage="partial", changed=False,
                                              checks=[{"name": "profileEntry", "ok": True}],
                                              notVerified=["remarkDialog", "doneButton"])
        self.assertEqual((status, unsafe), ("skip", False))
        self.assertIn("remarkDialog", detail)

    def test_not_in_session_list_is_skip(self):
        status, _, unsafe = self.verdict(ok=False, op="pin", stage="notInSessionList", changed=False, checks=[])
        self.assertEqual((status, unsafe), ("skip", False))

    def test_partial_stage_with_failed_check_is_fail(self):
        status, _, unsafe = self.verdict(ok=False, op="remark", stage="partial", changed=False,
                                         checks=[{"name": "profileEntry", "ok": False}])
        self.assertEqual((status, unsafe), ("fail", False))

    def test_failed_check_stage_from_p8_is_fail(self):
        # P8 replaces stage "partial" with the first failed check's name.
        status, _, _ = self.verdict(ok=False, op="labels", stage="profileEntry", changed=False,
                                    checks=[{"name": "profileEntry", "ok": False}])
        self.assertEqual(status, "fail")

    def test_partial_with_changed_true_is_unsafe(self):
        status, _, unsafe = self.verdict(ok=False, op="remark", stage="partial", changed=True, checks=[])
        self.assertEqual((status, unsafe), ("fail", True))

    def test_agentx_preflight_timeout_is_at_least_180(self):
        self.assertGreaterEqual(st.AGENTX_PREFLIGHT_TIMEOUT, 180)


class AgentxTimeoutRunTests(PathsMixin, unittest.TestCase):
    def test_full_run_uses_agentx_timeout(self):
        seen = []

        class Recording(FakeBridge):
            def run(inner, op, payload=None, timeout=90):
                if op == "agentx_preflight":
                    seen.append(timeout)
                return super().run(op, payload, timeout)

        bridge = Recording(self)
        gateway = FakeGateway()
        test = st.SelfTest(bridge, gateway, config=st.load_config(Path("/nonexistent")),
                           clock=lambda: dt(2026, 11, 9, 12, 0),
                           build_reader=lambda: "4.2.0.9", dll_build_reader=lambda: "4.2.0.9", no_writes=True)
        test.run(force=True)
        self.assertTrue(seen)
        self.assertTrue(all(t >= 180 for t in seen), seen)


class LiveRoundFixTests(unittest.TestCase):
    """2026-11-09 live round: guards and the cosmetic list-position check."""

    def verdict(self, **data):
        return st._preflight_verdict(st.BridgeResult(ok=True, data=data, error=None, stage=None))

    def test_unread_guard_is_skip(self):
        status, detail, unsafe = self.verdict(ok=False, op="official_star", stage="unread_guard", changed=False,
                                              checks=[{"name": "dbState", "ok": True}],
                                              error="account has 4 unread message(s)")
        self.assertEqual((status, unsafe), ("skip", False))
        self.assertIn("unread", detail)

    def test_restore_plan_guard_is_skip(self):
        self.assertEqual(self.verdict(ok=False, stage="restore_plan", changed=False, checks=[])[0], "skip")

    def test_partial_with_only_list_position_failed_is_skip(self):
        checks = [{"name": "profileCard", "ok": True}, {"name": "sessionListPosition", "ok": False}]
        status, detail, unsafe = self.verdict(ok=False, op="remark", stage="sessionListPosition", changed=False,
                                              checks=checks, scope="entryPoints", notVerified=["remarkDialog"])
        self.assertEqual((status, unsafe), ("skip", False))
        self.assertIn("list order", detail)

    def test_complete_with_only_list_position_failed_is_pass(self):
        checks = [{"name": "menuClosed", "ok": True}, {"name": "sessionListPosition", "ok": False}]
        status, detail, unsafe = self.verdict(ok=False, op="pin", stage="sessionListPosition", changed=False,
                                              checks=checks)
        self.assertEqual((status, unsafe), ("pass", False))

    def test_list_position_plus_real_failure_is_fail(self):
        checks = [{"name": "menuClosed", "ok": False}, {"name": "sessionListPosition", "ok": False}]
        status, _, _ = self.verdict(ok=False, op="pin", stage="menuClosed", changed=False, checks=checks)
        self.assertEqual(status, "fail")

    def test_guard_with_real_failed_check_is_fail(self):
        status, _, _ = self.verdict(ok=False, stage="unread_guard", changed=False,
                                    checks=[{"name": "dbState", "ok": False}])
        self.assertEqual(status, "fail")


# -- 2026-11-09: several safe targets per feature, friend for profile ops -----
FRIEND, FRIEND2, FRIEND3 = "wxid_friend00000a", "friend0000b", "wxid_friend00000c"
G1, G2, G3 = "111@chatroom", "222@chatroom", "333@chatroom"


def guard(stage, **extra):
    return st.BridgeResult(ok=True, data={"ok": False, "stage": stage, "changed": False, "checks": [],
                                          "error": "refused before UI", **extra}, error=None, stage=None)


def ok_result(**extra):
    return st.BridgeResult(ok=True, data=dict(PREFLIGHT_OK, **extra), error=None, stage=None)


class TargetBridge(FakeBridge):
    """FakeBridge that allows configured chatroom receivers for send_text_preflight."""

    def __init__(self, test, plan=None, **kw):
        super().__init__(test, **kw)
        self.plan = plan or {}

    def run(self, op, payload=None, timeout=90):
        payload = payload or {}
        if op == "send_text_preflight" and payload.get("receiver") != "filehelper":
            self.test.assertTrue(payload["receiver"].endswith("@chatroom"), payload)
            self.calls.append((op, dict(payload)))
            fn = self.plan.get(("send_text_preflight", payload["receiver"]))
            return fn() if fn else ok_result()
        if op == "agentx_preflight":
            fn = self.plan.get((payload.get("op"), payload.get("target")))
            if fn:
                self.calls.append((op, dict(payload)))
                return fn()
        if op == "create_group_preflight":
            self.test.assertFalse(payload["memberWxid"].endswith("@chatroom"))
            self.calls.append((op, dict(payload)))
            fn = self.plan.get(("create_group", payload["memberWxid"]))
            return fn() if fn else ok_result()
        return super().run(op, payload, timeout)

    def targets(self, op, field="target", sub=None):
        return [p.get(field) for o, p in self.calls if o == op and (sub is None or p.get("op") == sub)]


class TargetListTests(unittest.TestCase):
    def test_single_list_dedupe_and_kind(self):
        self.assertEqual(st.target_list(FRIEND, group=False), [FRIEND])
        self.assertEqual(st.target_list([FRIEND, FRIEND2, FRIEND, "", None, 5], group=False), [FRIEND, FRIEND2])
        self.assertEqual(st.target_list([G1, FRIEND], group=True), [G1])
        self.assertEqual(st.target_list([G1, FRIEND], group=False), [FRIEND])
        self.assertEqual(st.target_list(["filehelper", "bad id;", "x"], group=False), [])
        self.assertEqual(st.target_list(None, group=True), [])

    def test_guarded_only_for_clean_refusals(self):
        self.assertEqual(st._guarded(guard("unread_guard")), "unread_guard")
        self.assertEqual(st._guarded(guard("no_session")), "no_session")
        self.assertIsNone(st._guarded(ok_result()))
        self.assertIsNone(st._guarded(guard("partial")))
        self.assertIsNone(st._guarded(guard("unread_guard", changed=True)))
        bad = guard("unread_guard"); bad.data["checks"] = [{"name": "x", "ok": False}]
        self.assertIsNone(st._guarded(bad))
        self.assertIsNone(st._guarded(st.BridgeResult(ok=False, data={"stage": "unread_guard"}, error="x")))

    def test_profile_friend_is_a_known_config_key(self):
        cfg = st.load_config(Path("/nonexistent"))
        self.assertIn("profile_friend", cfg["safeTargets"])


class SafeTargetRunTests(PathsMixin, unittest.TestCase):
    def run_with(self, plan, targets):
        cfg = st.load_config(Path("/nonexistent"))
        cfg["safeTargets"].update(targets)
        bridge = TargetBridge(self, plan)
        test = st.SelfTest(bridge, FakeGateway(), config=cfg, clock=Clock(dt(2026, 11, 9, 5, 0)),
                           build_reader=lambda: "4.2.0.9", dll_build_reader=lambda: "4.2.0.9", no_writes=True,
                           idle_reader=lambda: 9999.0)
        test.run(force=True)
        return bridge, json.loads(st.SELFTEST_PATH.read_text(encoding="utf-8"))

    def test_friend_guarded_then_next_friend_proves_dialog(self):
        plan = {}
        for op in ("remark", "labels", "phone", "create_label"):
            plan[(op, FRIEND)] = lambda: guard("unread_guard", unread=3)
            plan[(op, FRIEND2)] = lambda: ok_result(stage="complete")
        bridge, state = self.run_with(plan, {"profile_friend": [FRIEND, FRIEND2, FRIEND3]})
        for op in ("remark", "labels", "phone", "create_label"):
            self.assertEqual(bridge.targets("agentx_preflight", sub=op), [FRIEND, FRIEND2], op)
            f = state["features"][op]
            self.assertEqual(f["status"], "pass", f)
            self.assertIn(f"target {FRIEND2}", f["detail"])
            self.assertIn(f"{FRIEND}:unread_guard", f["detail"])

    def test_all_friends_guarded_falls_back_to_own_card(self):
        plan = {("remark", FRIEND): lambda: guard("notInSessionList"),
                ("remark", None): lambda: ok_result(ok=False, stage="partial", scope="entryPoints",
                                                    notVerified=["remarkDialog"])}
        bridge, state = self.run_with(plan, {"profile_friend": FRIEND})
        self.assertEqual(bridge.targets("agentx_preflight", sub="remark"), [FRIEND, None])
        self.assertEqual(state["features"]["remark"]["status"], "skip")
        self.assertIn("partial", state["features"]["remark"]["detail"])

    def test_no_friend_configured_uses_own_card_only(self):
        bridge, _ = self.run_with({}, {})
        self.assertEqual(bridge.targets("agentx_preflight", sub="labels"), [None])

    def test_group_candidates_in_order(self):
        plan = {("send_text_preflight", G1): lambda: guard("unread_guard"),
                ("send_text_preflight", G2): lambda: ok_result(),
                ("send_at", G1): lambda: guard("unread_guard"),
                ("send_at", G2): lambda: guard("no_session"),
                ("send_at", G3): lambda: st.BridgeResult(ok=True, data={
                    "ok": False, "stage": "requires_typing", "changed": False,
                    "checks": [{"name": "groupInput", "ok": True}, {"name": "mentionPicker", "ok": False}]})}
        bridge, state = self.run_with(plan, {"group_text": [G1, G2, G3], "send_at": [G1, G2, G3],
                                             "create_group_member": [FRIEND]})
        self.assertEqual(bridge.targets("send_text_preflight", field="receiver")[-3:], [G1, G2, "filehelper"])
        self.assertEqual(state["features"]["send.group_preflight"]["status"], "pass")
        self.assertEqual(bridge.targets("agentx_preflight", sub="send_at"), [G1, G2, G3])
        self.assertEqual(state["features"]["send_at"]["status"], "pass")
        self.assertIn(f"target {G3}", state["features"]["send_at"]["detail"])
        self.assertEqual(bridge.targets("create_group_preflight", field="memberWxid"), [FRIEND])
        self.assertEqual(state["features"]["create_group"]["status"], "pass")

    def test_all_group_candidates_guarded_is_skip(self):
        plan = {("send_text_preflight", G1): lambda: guard("unread_guard"),
                ("send_text_preflight", G2): lambda: guard("no_session")}
        _, state = self.run_with(plan, {"group_text": [G1, G2]})
        f = state["features"]["send.group_preflight"]
        self.assertEqual(f["status"], "skip")
        self.assertIn(f"{G1}:unread_guard", f["detail"])

    def test_unsafe_candidate_stops_the_rest(self):
        plan = {("remark", FRIEND): lambda: st.BridgeResult(ok=True, data={
                    "ok": False, "stage": "unsafe_state", "changed": False,
                    "checks": [{"name": "dialogCancelled", "ok": False}]}),
                ("send_text_preflight", G1): lambda: self.fail("must not run after an unsafe state")}
        bridge, state = self.run_with(plan, {"profile_friend": [FRIEND, FRIEND2], "group_text": G1})
        self.assertEqual(bridge.targets("agentx_preflight", sub="remark"), [FRIEND])
        self.assertEqual(state["features"]["remark"]["status"], "fail")
        self.assertEqual(state["overall"], "fail")
        for key in ("labels", "send.group_preflight"):
            self.assertEqual(state["features"][key]["status"], "skip")
            self.assertIn("aborted", state["features"][key]["detail"])


class SendPathGuardShapeTests(unittest.TestCase):
    """P3 send_text_preflight guards add a failed check named after the refusal (live 2026-11-09)."""

    def res(self, **data):
        return st.BridgeResult(ok=True, data=data, error=None, stage=None)

    def test_unread_guard_with_its_own_failed_check(self):
        r = self.res(ok=False, stage="unread_guard", changed=False,
                     checks=[{"name": "resolve_target", "ok": True}, {"name": "unread_guard", "ok": False,
                                                                       "detail": "unread=22"}])
        self.assertEqual(st._guarded(r), "unread_guard")
        status, detail, unsafe = st._preflight_verdict(r)
        self.assertEqual((status, unsafe), ("skip", False))
        self.assertIn("unread=22", detail)
        self.assertNotIn("list order", detail)

    def test_no_session_with_session_row_check(self):
        r = self.res(ok=False, stage="no_session", changed=False,
                     checks=[{"name": "resolve_target", "ok": True}, {"name": "session_row", "ok": False}])
        self.assertEqual(st._guarded(r), "no_session")
        self.assertEqual(st._preflight_verdict(r)[0], "skip")

    def test_guard_check_name_does_not_hide_other_failures(self):
        r = self.res(ok=False, stage="unread_guard", changed=False,
                     checks=[{"name": "resolve_target", "ok": False}, {"name": "unread_guard", "ok": False}])
        self.assertIsNone(st._guarded(r))
        self.assertEqual(st._preflight_verdict(r)[0], "fail")

    def test_navigate_failure_is_not_a_guard(self):
        r = self.res(ok=False, stage="navigate", changed=False,
                     checks=[{"name": "unread_guard", "ok": True}, {"name": "navigate", "ok": False}])
        self.assertIsNone(st._guarded(r))
        self.assertEqual(st._preflight_verdict(r)[0], "fail")

    def test_send_at_requires_typing_with_cosmetic_list_check_passes(self):
        r = self.res(ok=False, stage="requires_typing", changed=False,
                     checks=[{"name": "groupInput", "ok": True}, {"name": "draftEmpty", "ok": True},
                             {"name": "mentionPicker", "ok": False},
                             {"name": "sessionListPosition", "ok": False}])
        self.assertEqual(st._preflight_verdict(r)[0], "pass")


class GroupGuardCandidateRunTests(PathsMixin, unittest.TestCase):
    def test_p3_unread_guard_passes_over_to_next_group(self):
        def p3_guard():
            return st.BridgeResult(ok=True, data={"ok": False, "stage": "unread_guard", "changed": False,
                                                  "checks": [{"name": "resolve_target", "ok": True},
                                                             {"name": "unread_guard", "ok": False}]})
        plan = {("send_text_preflight", G1): p3_guard, ("send_text_preflight", G2): lambda: ok_result()}
        cfg = st.load_config(Path("/nonexistent"))
        cfg["safeTargets"].update({"group_text": [G1, G2]})
        bridge = TargetBridge(self, plan)
        st.SelfTest(bridge, FakeGateway(), config=cfg, clock=Clock(dt(2026, 11, 9, 5, 0)),
                    build_reader=lambda: "4.2.0.9", dll_build_reader=lambda: "4.2.0.9", no_writes=True,
                    idle_reader=lambda: 9999.0).run(force=True)
        state = json.loads(st.SELFTEST_PATH.read_text(encoding="utf-8"))
        self.assertEqual(bridge.targets("send_text_preflight", field="receiver")[-3:], [G1, G2, "filehelper"])
        self.assertEqual(state["features"]["send.group_preflight"]["status"], "pass")


class RealPersonSafetyTests(PathsMixin, unittest.TestCase):
    """Review 2026-11-09: owner-activity gate, marked-read detection, config errors."""

    def run_with(self, plan, targets, idle=9999.0, bridge_cls=None, **kw):
        cfg = st.load_config(Path("/nonexistent"))
        cfg["safeTargets"].update(targets)
        bridge = (bridge_cls or TargetBridge)(self, plan)
        test = st.SelfTest(bridge, FakeGateway(), config=cfg, clock=Clock(dt(2026, 11, 9, 5, 0)),
                           build_reader=lambda: "4.2.0.9", dll_build_reader=lambda: "4.2.0.9",
                           no_writes=True, idle_reader=lambda: idle, **kw)
        test.run(force=True)
        return bridge, json.loads(st.SELFTEST_PATH.read_text(encoding="utf-8"))

    def test_owner_active_skips_real_people_but_keeps_own_card(self):
        bridge, state = self.run_with({}, {"profile_friend": [FRIEND], "group_text": [G1], "send_at": G1,
                                           "create_group_member": FRIEND}, idle=12.0)
        self.assertEqual(bridge.targets("agentx_preflight", sub="remark"), [None])
        self.assertIn("owner_active", state["features"]["remark"]["detail"])
        for key in ("send.group_preflight", "send_at", "create_group"):
            self.assertEqual(state["features"][key]["status"], "skip", key)
            self.assertIn("owner", state["features"][key]["detail"])
        self.assertNotIn(G1, bridge.targets("send_text_preflight", field="receiver"))
        self.assertEqual(bridge.targets("create_group_preflight", field="memberWxid"), [])

    def test_idle_gate_disabled_with_zero(self):
        cfg_targets = {"profile_friend": [FRIEND]}
        cfg = st.load_config(Path("/nonexistent"))
        cfg["safeTargets"].update(cfg_targets)
        cfg["ownerIdleSeconds"] = 0
        bridge = TargetBridge(self, {})
        st.SelfTest(bridge, FakeGateway(), config=cfg, clock=Clock(dt(2026, 11, 9, 5, 0)),
                    build_reader=lambda: "4.2.0.9", dll_build_reader=lambda: "4.2.0.9",
                    no_writes=True, idle_reader=lambda: 1.0).run(force=True)
        self.assertEqual(bridge.targets("agentx_preflight", sub="remark"), [FRIEND])

    def test_message_arriving_while_open_is_reported_as_marked_read(self):
        class HistoryBridge(TargetBridge):
            tails = {}

            def run(inner, op, payload=None, timeout=90):
                payload = payload or {}
                if op == "history_page" and payload.get("chatId") == FRIEND:
                    inner.calls.append((op, dict(payload)))
                    n = inner.tails.get(FRIEND, 0)
                    inner.tails[FRIEND] = n + 1
                    rows = [{"sort_seq": 10, "sender_username": FRIEND}]
                    if n % 2 == 1 and n < 2:  # after the first remark preflight: one new incoming row
                        rows.append({"sort_seq": 11, "sender_username": FRIEND})
                    return st.BridgeResult(ok=True, data={"data": rows})
                if op == "chats":
                    inner.calls.append((op, dict(payload)))
                    return st.BridgeResult(ok=True, data=[{"chatId": FRIEND, "unread": 0}])
                return super().run(op, payload, timeout)

        bridge, state = self.run_with({}, {"profile_friend": [FRIEND]}, bridge_cls=HistoryBridge)
        self.assertEqual(state["markedRead"][0]["chat"], FRIEND)
        self.assertEqual(state["markedRead"][0]["count"], 1)
        self.assertIn("marked read", state["features"]["remark"]["detail"])
        self.assertTrue(st.should_push_summary({"overall": state["overall"], "weixinBuild": "4.2.0.9"}, state))
        self.assertIn("NOTE new messages", st.summary_line(state, None))

    def test_still_unread_new_message_is_not_reported(self):
        class HistoryBridge(TargetBridge):
            n = 0

            def run(inner, op, payload=None, timeout=90):
                payload = payload or {}
                if op == "history_page" and payload.get("chatId") == FRIEND:
                    inner.n += 1
                    rows = [{"sort_seq": 10, "sender_username": FRIEND}]
                    if inner.n == 2:
                        rows.append({"sort_seq": 11, "sender_username": FRIEND})
                    return st.BridgeResult(ok=True, data={"data": rows})
                if op == "chats":
                    return st.BridgeResult(ok=True, data=[{"chatId": FRIEND, "unread": 1}])
                return super().run(op, payload, timeout)

        _, state = self.run_with({}, {"profile_friend": [FRIEND]}, bridge_cls=HistoryBridge)
        self.assertNotIn("markedRead", state)

    def test_wrong_kind_ids_are_reported_not_silently_dropped(self):
        _, state = self.run_with({}, {"group_text": [FRIEND], "create_group_member": G1,
                                      "profile_friend": [G1]})
        self.assertEqual(state["features"]["send.group_preflight"]["status"], "fail")
        self.assertIn("expected a group id", state["features"]["send.group_preflight"]["detail"])
        self.assertEqual(state["features"]["create_group"]["status"], "fail")
        self.assertEqual(state["features"]["remark"]["status"], "fail")
        self.assertIn("config:", state["features"]["remark"]["detail"])

    def test_single_default_target_detail_is_unchanged(self):
        _, state = self.run_with({}, {})
        self.assertNotIn("[target", state["features"]["pin"]["detail"])
        self.assertNotIn("[passed over", state["features"]["remark"]["detail"])

    def test_target_note_keeps_annotation_on_long_detail(self):
        note = st._target_note("x" * 400, FRIEND, [f"{G1}:unread_guard"])
        self.assertLessEqual(len(note), 300)
        self.assertIn(f"[target {FRIEND}]", note)
        self.assertIn(f"{G1}:unread_guard", note)

    def test_failure_to_return_to_filehelper_is_unsafe(self):
        class NoReturn(TargetBridge):
            def run(inner, op, payload=None, timeout=90):
                payload = payload or {}
                if (op == "send_text_preflight" and payload.get("receiver") == "filehelper"
                        and any(p.get("receiver") == G1 for o, p in inner.calls if o == op)):
                    inner.calls.append((op, dict(payload)))
                    return st.BridgeResult(ok=True, data={"ok": False, "stage": "navigate", "changed": False,
                                                          "checks": [{"name": "navigate", "ok": False}]})
                return super().run(op, payload, timeout)

        _, state = self.run_with({}, {"group_text": G1}, bridge_cls=NoReturn)
        self.assertEqual(state["features"]["send.group_preflight"]["status"], "fail")
        self.assertEqual(state["unsafeUi"], "send_text_preflight (return to filehelper)")
        self.assertEqual(state["overall"], "fail")


class SecondReviewTests(PathsMixin, unittest.TestCase):
    """Second adversarial review, 2026-11-09."""

    def selftest(self, bridge, targets, idle=9999.0, no_writes=True, gateway=None, **cfg_over):
        cfg = st.load_config(Path("/nonexistent"))
        cfg["safeTargets"].update(targets)
        cfg.update(cfg_over)
        return st.SelfTest(bridge, gateway or FakeGateway(), config=cfg, clock=Clock(dt(2026, 11, 9, 5, 0)),
                           build_reader=lambda: "4.2.0.9", dll_build_reader=lambda: "4.2.0.9",
                           no_writes=no_writes, idle_reader=lambda: idle)

    def state(self):
        return json.loads(st.SELFTEST_PATH.read_text(encoding="utf-8"))

    def test_idle_threshold_parse(self):
        self.assertEqual(st.idle_threshold(0), 0.0)
        self.assertEqual(st.idle_threshold("120"), 120.0)
        for bad in (None, False, True, float("nan"), float("inf"), -5, "x", [1]):
            self.assertEqual(st.idle_threshold(bad), 300.0, bad)

    def test_unknown_idle_time_skips_real_people(self):
        bridge = TargetBridge(self, {})
        self.selftest(bridge, {"profile_friend": FRIEND, "group_text": G1}, idle=None).run(force=True)
        state = self.state()
        self.assertEqual(bridge.targets("agentx_preflight", sub="remark"), [None])
        self.assertIn("owner_activity_unknown", state["features"]["remark"]["detail"])
        self.assertEqual(state["features"]["send.group_preflight"]["status"], "skip")

    def test_order_leave_group_before_marked_read_check(self):
        class Order(TargetBridge):
            def run(inner, op, payload=None, timeout=90):
                return super().run(op, payload, timeout)

        bridge = Order(self, {})
        self.selftest(bridge, {"group_text": G1}).run(force=True)
        seq = [(o, p.get("receiver") or p.get("chatId")) for o, p in bridge.calls
               if o in ("send_text_preflight", "history_page") and (p.get("receiver") or p.get("chatId")) != "filehelper"
               or (o == "send_text_preflight" and p.get("receiver") == "filehelper")]
        i_group = seq.index(("send_text_preflight", G1))
        tail = seq[i_group + 1:i_group + 3]
        self.assertEqual(tail, [("send_text_preflight", "filehelper"), ("history_page", G1)])

    def test_untouched_group_failure_does_not_return_or_go_unsafe(self):
        plan = {("send_text_preflight", G1): lambda: st.BridgeResult(
            ok=False, data={"stage": "bridge_lock", "dispatchAttempted": False}, error="lock", stage="bridge_lock",
            dispatchAttempted=False)}
        bridge = TargetBridge(self, plan)
        self.selftest(bridge, {"group_text": G1}).run(force=True)
        state = self.state()
        receivers = bridge.targets("send_text_preflight", field="receiver")
        self.assertEqual(receivers.count("filehelper"), 1)  # only ui.navigate, no return trip
        self.assertIsNone(state["unsafeUi"])
        self.assertEqual(state["features"]["send.group_preflight"]["status"], "fail")
        self.assertNotIn("history_page", [o for o, p in bridge.calls if p.get("chatId") == G1][1:])

    def test_unverifiable_unread_is_reported_as_unverified(self):
        class Hist(TargetBridge):
            n = 0

            def run(inner, op, payload=None, timeout=90):
                payload = payload or {}
                if op == "history_page" and payload.get("chatId") == FRIEND:
                    inner.n += 1
                    rows = [{"sort_seq": 10, "sender_username": FRIEND}]
                    if inner.n == 2:
                        rows.append({"sort_seq": 12, "sender_username": FRIEND})
                    return st.BridgeResult(ok=True, data={"data": rows})
                if op == "chats":
                    return st.BridgeResult(ok=False, data={}, error="busy")
                return super().run(op, payload, timeout)

        self.selftest(Hist(self, {}), {"profile_friend": FRIEND}).run(force=True)
        entry = self.state()["markedRead"][0]
        self.assertTrue(entry["unverified"])
        self.assertIn("(unverified)", st.summary_line(self.state(), None))

    def test_pending_notice_carried_until_pushed(self):
        class Hist(TargetBridge):
            n = 0

            def run(inner, op, payload=None, timeout=90):
                payload = payload or {}
                if op == "history_page" and payload.get("chatId") == FRIEND:
                    inner.n += 1
                    rows = [{"sort_seq": 10, "sender_username": FRIEND}]
                    if inner.n == 2:
                        rows.append({"sort_seq": 11, "sender_username": FRIEND})
                    return st.BridgeResult(ok=True, data={"data": rows})
                if op == "chats":
                    return st.BridgeResult(ok=True, data=[{"chatId": FRIEND, "unread": 0}])
                return super().run(op, payload, timeout)

        self.selftest(Hist(self, {}), {"profile_friend": FRIEND}, no_writes=True).run(force=True)
        first = self.state()
        self.assertEqual(first["pendingMarkedRead"][0]["chat"], FRIEND)
        self.assertFalse(first["summaryPush"]["pushed"])
        gateway = FakeGateway()
        self.selftest(TargetBridge(self, {}), {}, no_writes=False, gateway=gateway).run(force=True)
        second = self.state()
        self.assertNotIn("pendingMarkedRead", second)
        self.assertTrue(any("NOTE new messages" in text for text, _ in gateway.sent))

    def test_ui_level_not_in_session_list_is_a_failure(self):
        res = st.BridgeResult(ok=True, data={"ok": False, "stage": "notInSessionList", "changed": False,
                                             "checks": [{"name": "uiaAttach", "ok": True},
                                                        {"name": "notInSessionList", "ok": False}]})
        self.assertIsNone(st._guarded(res))
        self.assertEqual(st._preflight_verdict(res)[0], "fail")
        pre_ui = st.BridgeResult(ok=True, data={"ok": False, "stage": "notInSessionList", "changed": False,
                                                "checks": []})
        self.assertEqual(st._guarded(pre_ui), "notInSessionList")
        self.assertEqual(st._preflight_verdict(pre_ui)[0], "skip")


class LeaveGroupAfterFoldTests(PathsMixin, unittest.TestCase):
    def test_return_trip_also_after_fold_back_closed_the_group(self):
        plan = {("send_text_preflight", G1): lambda: ok_result(
            stickyFold={"expanded": True, "clicked": True, "restored": True, "chatOpenAfter": False})}
        bridge = TargetBridge(self, plan)
        cfg = st.load_config(Path("/nonexistent"))
        cfg["safeTargets"].update({"group_text": G1})
        st.SelfTest(bridge, FakeGateway(), config=cfg, clock=Clock(dt(2026, 11, 9, 5, 0)),
                    build_reader=lambda: "4.2.0.9", dll_build_reader=lambda: "4.2.0.9", no_writes=True,
                    idle_reader=lambda: 9999.0).run(force=True)
        state = json.loads(st.SELFTEST_PATH.read_text(encoding="utf-8"))
        receivers = bridge.targets("send_text_preflight", field="receiver")
        self.assertEqual(receivers.count("filehelper"), 2)  # ui.navigate + the return trip
        self.assertEqual(state["features"]["send.group_preflight"]["status"], "pass")


class LeaveGroupStillOpenTests(PathsMixin, unittest.TestCase):
    def run_plan(self, result):
        bridge = TargetBridge(self, {("send_text_preflight", G1): lambda: result})
        cfg = st.load_config(Path("/nonexistent"))
        cfg["safeTargets"].update({"group_text": G1})
        st.SelfTest(bridge, FakeGateway(), config=cfg, clock=Clock(dt(2026, 11, 9, 5, 0)),
                    build_reader=lambda: "4.2.0.9", dll_build_reader=lambda: "4.2.0.9", no_writes=True,
                    idle_reader=lambda: 9999.0).run(force=True)
        return bridge.targets("send_text_preflight", field="receiver").count("filehelper")

    def test_chat_still_open_after_fold_back_returns_to_filehelper(self):
        r = ok_result(stickyFold={"expanded": True, "clicked": True, "restored": True, "chatOpenAfter": True})
        self.assertEqual(self.run_plan(r), 2)

    def test_unknown_chat_state_returns_to_filehelper(self):
        r = ok_result(stickyFold={"expanded": True, "clicked": True, "restored": True})
        self.assertEqual(self.run_plan(r), 2)

    def test_failed_probe_with_restored_fold_still_returns(self):
        r = st.BridgeResult(ok=True, data={"ok": False, "stage": "navigate", "changed": False,
                                           "checks": [{"name": "navigate", "ok": False}],
                                           "stickyFold": {"expanded": True, "clicked": True, "restored": True,
                                                          "chatOpenAfter": False}})
        self.assertEqual(self.run_plan(r), 2)


class FoldMarkerAndSendAtOrderTests(PathsMixin, unittest.TestCase):
    def selftest(self, bridge, targets, no_writes=True, gateway=None):
        cfg = st.load_config(Path("/nonexistent"))
        cfg["safeTargets"].update(targets)
        return st.SelfTest(bridge, gateway or FakeGateway(), config=cfg, clock=Clock(dt(2026, 11, 9, 5, 0)),
                           build_reader=lambda: "4.2.0.9", dll_build_reader=lambda: "4.2.0.9",
                           no_writes=no_writes, idle_reader=lambda: 9999.0)

    def test_leftover_fold_marker_is_reported_then_cleared_after_push(self):
        st.STICKY_FOLD_MARKER_PATH.write_text(json.dumps({"at": 1, "query": "9@chatroom"}), encoding="utf-8")
        gateway = FakeGateway()
        self.selftest(TargetBridge(self, {}), {}, no_writes=False, gateway=gateway).run(force=True)
        state = json.loads(st.SELFTEST_PATH.read_text(encoding="utf-8"))
        self.assertEqual(state["stickyFoldMarker"]["query"], "9@chatroom")
        self.assertTrue(any("pinned chat list may have been left expanded" in t for t, _ in gateway.sent))
        self.assertFalse(st.STICKY_FOLD_MARKER_PATH.exists())

    def test_marker_kept_when_summary_cannot_be_pushed(self):
        st.STICKY_FOLD_MARKER_PATH.write_text("{}", encoding="utf-8")
        self.selftest(TargetBridge(self, {}), {}, no_writes=True).run(force=True)
        self.assertTrue(st.STICKY_FOLD_MARKER_PATH.exists())

    def test_send_at_runs_after_a_group_preflight_closed_the_chat(self):
        class OpenChat(TargetBridge):
            open = "filehelper"

            def run(inner, op, payload=None, timeout=90):
                payload = payload or {}
                if op == "send_text_preflight" and payload.get("receiver") == G1:
                    inner.calls.append((op, dict(payload)))
                    inner.open = None  # 4.2.0.9: folding back closed the folded group
                    return ok_result(stickyFold={"expanded": True, "clicked": True, "restored": True,
                                                 "chatOpenAfter": False})
                if op == "send_text_preflight" and payload.get("receiver") == "filehelper":
                    inner.open = "filehelper"
                if op == "agentx_preflight" and payload.get("op") == "send_at":
                    inner.calls.append((op, dict(payload)))
                    if inner.open is None:
                        return st.BridgeResult(ok=True, data={
                            "ok": False, "stage": "restore_plan", "changed": False,
                            "checks": [{"name": "uiaAttach", "ok": True},
                                       {"name": "restore_plan", "ok": False}]})
                    return st.BridgeResult(ok=True, data={
                        "ok": False, "stage": "requires_typing", "changed": False,
                        "checks": [{"name": "groupInput", "ok": True}, {"name": "mentionPicker", "ok": False}]})
                return super().run(op, payload, timeout)

        bridge = OpenChat(self, {})
        self.selftest(bridge, {"group_text": G1, "send_at": [G1, G2]}).run(force=True)
        state = json.loads(st.SELFTEST_PATH.read_text(encoding="utf-8"))
        self.assertEqual(state["features"]["send_at"]["status"], "pass", state["features"]["send_at"])


class FinalReviewTests(PathsMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._pause = st.RETURN_RETRY_PAUSE_S
        st.RETURN_RETRY_PAUSE_S = 0

    def tearDown(self):
        st.RETURN_RETRY_PAUSE_S = self._pause
        super().tearDown()

    def selftest(self, bridge, targets, no_writes=True, gateway=None):
        cfg = st.load_config(Path("/nonexistent"))
        cfg["safeTargets"].update(targets)
        return st.SelfTest(bridge, gateway or FakeGateway(), config=cfg, clock=Clock(dt(2026, 11, 9, 5, 0)),
                           build_reader=lambda: "4.2.0.9", dll_build_reader=lambda: "4.2.0.9",
                           no_writes=no_writes, idle_reader=lambda: 9999.0)

    def test_marker_in_flight_rules(self):
        import os, time as _t
        self.assertTrue(st.fold_marker_in_flight({"at": _t.time() - 10}))
        self.assertFalse(st.fold_marker_in_flight({"at": 1}))
        self.assertFalse(st.fold_marker_in_flight({"at": 1, "pid": os.getpid()}))  # alive but not a bridge worker

    def test_recent_marker_is_not_reported_and_kept(self):
        import time as _t
        st.STICKY_FOLD_MARKER_PATH.write_text(json.dumps({"at": _t.time()}), encoding="utf-8")
        gateway = FakeGateway()
        self.selftest(TargetBridge(self, {}), {}, no_writes=False, gateway=gateway).run(force=True)
        state = json.loads(st.SELFTEST_PATH.read_text(encoding="utf-8"))
        self.assertNotIn("stickyFoldMarker", state)
        self.assertTrue(st.STICKY_FOLD_MARKER_PATH.exists())

    def test_notices_kept_when_push_accepted_but_not_delivered(self):
        st.STICKY_FOLD_MARKER_PATH.write_text(json.dumps({"at": 1}), encoding="utf-8")
        gateway = FakeGateway(status="failed_retryable")
        self.selftest(TargetBridge(self, {}), {}, no_writes=False, gateway=gateway).run(force=True)
        state = json.loads(st.SELFTEST_PATH.read_text(encoding="utf-8"))
        self.assertTrue(state["summaryPush"]["pushed"])
        self.assertFalse(state["summaryPush"]["delivered"])
        self.assertTrue(st.STICKY_FOLD_MARKER_PATH.exists())

    def test_busy_bridge_on_return_is_fail_not_unsafe(self):
        class Busy(TargetBridge):
            def run(inner, op, payload=None, timeout=90):
                payload = payload or {}
                if (op == "send_text_preflight" and payload.get("receiver") == "filehelper"
                        and any(p.get("receiver") == G1 for o, p in inner.calls if o == op)):
                    inner.calls.append((op, dict(payload)))
                    return st.BridgeResult(ok=False, data={"stage": "bridge_lock", "dispatchAttempted": False},
                                           error="lock", stage="bridge_lock", dispatchAttempted=False)
                return super().run(op, payload, timeout)

        bridge = Busy(self, {})
        self.selftest(bridge, {"group_text": G1}).run(force=True)
        state = json.loads(st.SELFTEST_PATH.read_text(encoding="utf-8"))
        self.assertEqual(state["features"]["send.group_preflight"]["status"], "fail")
        self.assertIn("busy bridge", state["features"]["send.group_preflight"]["detail"])
        self.assertIsNone(state["unsafeUi"])
        receivers = bridge.targets("send_text_preflight", field="receiver")
        self.assertEqual(receivers.count("filehelper"), 3)  # ui.navigate + two return attempts
