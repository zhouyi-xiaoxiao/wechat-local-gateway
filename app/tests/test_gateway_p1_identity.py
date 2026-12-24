"""P1 2026-11-09: Weixin build identity, detection backend exposure, window self-heal.

Runs on any OS: psutil is stubbed when absent and no Win32 call is made (the
window layer is a fake).  Deployed location: app\\tests\\ beside test_gateway_v4.py.
"""
import hashlib
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

_LIVE_HOME = pathlib.Path(__file__).resolve().parents[2]
if not os.environ.get("WECHAT_GATEWAY_HOME"):
    os.environ["WECHAT_GATEWAY_HOME"] = tempfile.mkdtemp(prefix="gateway-p1-test-home-")
if pathlib.Path(os.environ["WECHAT_GATEWAY_HOME"]).resolve() == _LIVE_HOME:
    raise RuntimeError("refusing to run tests with WECHAT_GATEWAY_HOME set to the live gateway home")

try:  # psutil is present on the Windows host; stub it elsewhere
    import psutil  # noqa: F401
except ImportError:
    stub = types.ModuleType("psutil")

    class _PsutilError(Exception):
        pass

    stub.AccessDenied = type("AccessDenied", (_PsutilError,), {})
    stub.NoSuchProcess = type("NoSuchProcess", (_PsutilError,), {})
    stub.ZombieProcess = type("ZombieProcess", (_PsutilError,), {})
    stub.Process = object
    stub.process_iter = lambda attrs=None: iter(())
    sys.modules["psutil"] = stub

ROOT = pathlib.Path(__file__).resolve().parent
for _candidate in (ROOT.parent / "gateway.py", ROOT.parent / "app" / "gateway.py"):
    if _candidate.exists():
        TARGET = _candidate
        break
else:
    raise RuntimeError("gateway.py not found next to the tests directory")
SPEC = importlib.util.spec_from_file_location("gateway_p1", TARGET)
gateway = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gateway)


class FakeProcess:
    def __init__(self, pid, exe, mapped):
        self.pid = pid
        self.info = {"pid": pid, "name": "Weixin.exe", "exe": exe}
        self._mapped = mapped

    def memory_maps(self, grouped=True):
        return [types.SimpleNamespace(path=path) for path in self._mapped]


class FakeWindows:
    def __init__(self, rows):
        self.rows = rows
        self.shown = []

    def top_level(self):
        return [dict(row) for row in self.rows]

    def show_async(self, hwnd, command):
        self.shown.append((hwnd, command))
        return True


def main_window(hwnd=0x1001, pid=4242, **overrides):
    row = {"hwnd": hwnd, "pid": pid, "title": "微信", "className": "Qt51514QWindowIcon",
           "visible": False, "iconic": False, "owner": 0, "rect": [100, 100, 1100, 900]}
    row.update(overrides)
    return row


class P1Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.install = base / "Tencent" / "Weixin"
        self.exe = self.install / "Weixin.exe"
        self.install.mkdir(parents=True)
        self.exe.write_bytes(b"MZ-launcher")
        self.state_dir = base / "state"
        self.build_path = self.state_dir / "weixin-build.json"
        self.selftest_path = self.state_dir / "selftest.json"
        for name, value in (("WEIXIN_BUILD_PATH", self.build_path), ("SELFTEST_PATH", self.selftest_path)):
            patcher = mock.patch.object(gateway, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Fake pids have no real Windows session; without this the session
        # filter in _find_exact_weixin drops them on Windows only.
        patcher = mock.patch.object(gateway, "_process_session_id", lambda pid: 1)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_dll(self, build, content=b"weixin-dll-bytes"):
        folder = self.install / build
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "Weixin.dll"
        path.write_bytes(content)
        return path

    def state(self, **config):
        cfg = {"bind": "127.0.0.1", "port": 3211}
        cfg.update(config)
        state = gateway.GatewayState(cfg)
        state.weixin_executable = self.exe.resolve()
        return state


class BuildIdentityTests(P1Base):
    def test_any_version_folder_matches_and_keepalive_is_healthy(self):
        dll = self.make_dll("4.2.0.9")
        state = self.state()
        process = FakeProcess(4242, str(self.exe), [str(self.install / "x.dll"), str(dll)])
        with mock.patch.object(gateway.psutil, "process_iter", lambda attrs=None: iter([process]), create=True):
            keepalive = state._ensure_weixin_running()
        self.assertEqual(keepalive["action"], "healthy")
        self.assertEqual(keepalive["weixinBuild"], "4.2.0.9")
        self.assertEqual(state._weixin_main_pid, 4242)

    def test_foreign_or_unversioned_dll_is_not_a_match(self):
        other = pathlib.Path(self.tmp.name) / "Other" / "4.2.0.9"
        other.mkdir(parents=True)
        (other / "Weixin.dll").write_bytes(b"x")
        plain = self.install / "Weixin.dll"
        plain.write_bytes(b"x")
        state = self.state()
        process = FakeProcess(7, str(self.exe), [str(other / "Weixin.dll"), str(plain)])
        with mock.patch.object(gateway.psutil, "process_iter", lambda attrs=None: iter([process]), create=True):
            keepalive = state._ensure_weixin_running()
        self.assertEqual(keepalive["action"], "starting-or-incompatible-no-action")
        self.assertIsNone(state._weixin_main_pid)

    def test_build_file_written_once_per_build_with_previous_and_sha(self):
        dll = self.make_dll("4.2.0.9", b"build-4209")
        state = self.state()
        state._weixin_main_pid = 4242
        state._weixin_dll_by_pid = {4242: os.path.realpath(dll)}
        hashes = []
        real_sha = gateway.sha256_file

        def counting_sha(path):
            hashes.append(path)
            return real_sha(path)

        writes = []
        real_write = gateway.write_json_atomic

        def counting_write(path, value):
            writes.append(dict(value))
            return real_write(path, value)

        with mock.patch.object(gateway, "sha256_file", counting_sha), \
                mock.patch.object(gateway, "write_json_atomic", counting_write):
            first = state._refresh_weixin_build()
            state._refresh_weixin_build()
            state._refresh_weixin_build()
        self.assertEqual(len(hashes), 1)
        self.assertEqual(len(writes), 1)
        on_disk = json.loads(self.build_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["build"], "4.2.0.9")
        self.assertEqual(on_disk["dllSha256"], hashlib.sha256(b"build-4209").hexdigest())
        self.assertEqual(on_disk["previousBuild"], "4.1.15.13")
        self.assertIsNotNone(on_disk["changedAt"])
        self.assertEqual(on_disk["firstSeenAt"], first["firstSeenAt"])
        for key in ("build", "dllPath", "dllSha256", "firstSeenAt", "previousBuild", "changedAt"):
            self.assertIn(key, on_disk)

        # A restarted gateway reuses the stored sha for the same build.
        restarted = self.state()
        restarted._weixin_main_pid = 4242
        restarted._weixin_dll_by_pid = {4242: os.path.realpath(dll)}
        with mock.patch.object(gateway, "sha256_file", counting_sha):
            restarted._refresh_weixin_build()
        self.assertEqual(len(hashes), 1)
        self.assertEqual(restarted.status()["weixinBuild"], "4.2.0.9")

        # An update: new folder -> previousBuild/changedAt move, sha recomputed once.
        new_dll = self.make_dll("4.2.1.0", b"build-4210")
        restarted._weixin_dll_by_pid = {4242: os.path.realpath(new_dll)}
        with mock.patch.object(gateway, "sha256_file", counting_sha):
            updated = restarted._refresh_weixin_build()
            restarted._refresh_weixin_build()
        self.assertEqual(len(hashes), 2)
        self.assertEqual(updated["build"], "4.2.1.0")
        self.assertEqual(updated["previousBuild"], "4.2.0.9")
        self.assertEqual(updated["dllSha256"], hashlib.sha256(b"build-4210").hexdigest())
        status = restarted.status()
        self.assertEqual(status["buildChangedAt"], updated["changedAt"])
        self.assertEqual(status["expectedWeChatVersion"], "4.2.1.0")

    def test_first_seen_legacy_build_has_no_change(self):
        dll = self.make_dll("4.1.15.13")
        state = self.state()
        state._weixin_main_pid = 1
        state._weixin_dll_by_pid = {1: os.path.realpath(dll)}
        record = state._refresh_weixin_build()
        self.assertIsNone(record["previousBuild"])
        self.assertIsNone(record["changedAt"])

    def test_no_process_keeps_last_known_build_marked_not_live(self):
        self.state_dir.mkdir(parents=True)
        self.build_path.write_text(json.dumps({"build": "4.2.0.9", "changedAt": "2026-11-04T00:00:00+00:00"}),
                                   encoding="utf-8")
        state = self.state()
        state._refresh_weixin_build()
        status = state.status()
        self.assertEqual(status["weixinBuild"], "4.2.0.9")
        self.assertFalse(status["weixinBuildInfo"]["live"])


class SelftestExposureTests(P1Base):
    def write_selftest(self, build, overall="pass", features=None):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.selftest_path.write_text(json.dumps({
            "schema": 1, "weixinBuild": build, "startedAt": "2026-11-09T01:00:00+00:00",
            "finishedAt": "2026-11-09T01:05:00+00:00", "trigger": "build_change", "overall": overall,
            "features": features or {"send.text": {"status": "pass", "checkedAt": "t", "detail": "ok"},
                                     "pin": {"status": "fail", "checkedAt": "t", "detail": "menu"}},
        }), encoding="utf-8")

    def test_missing_selftest_marks_every_feature_unverified(self):
        state = self.state()
        caps = state.capabilities()
        self.assertFalse(caps["selftest"]["present"])
        self.assertEqual(set(caps["featureHealth"]), set(gateway.SELFTEST_FEATURES))
        self.assertTrue(all(v["status"] == "unverified" for v in caps["featureHealth"].values()))

    def test_current_build_selftest_is_exposed_verbatim(self):
        self.write_selftest("4.2.0.9", overall="degraded")
        state = self.state()
        state.weixin_build = {"build": "4.2.0.9", "changedAt": "c"}
        state._weixin_build_live = True
        for payload in (state.status(), state.capabilities()):
            self.assertEqual(payload["weixinBuild"], "4.2.0.9")
            self.assertEqual(payload["buildChangedAt"], "c")
            self.assertEqual(payload["selftest"]["overall"], "degraded")
            self.assertFalse(payload["selftest"]["stale"])
            self.assertEqual(payload["featureHealth"]["send.text"]["status"], "pass")
            self.assertEqual(payload["featureHealth"]["pin"]["status"], "fail")
            self.assertEqual(payload["featureHealth"]["mute"]["status"], "unverified")

    def test_selftest_of_other_build_is_stale_and_unverified(self):
        self.write_selftest("4.2.0.9")
        state = self.state()
        state.weixin_build = {"build": "4.2.1.0"}
        state._weixin_build_live = True
        status = state.status()
        self.assertTrue(status["selftest"]["stale"])
        self.assertIn("4.2.1.0", status["selftest"]["staleReason"])
        self.assertEqual(status["selftest"]["effectiveOverall"], "unverified")
        self.assertEqual(status["selftest"]["overall"], "pass")
        self.assertEqual(status["featureHealth"]["send.text"]["status"], "unverified")
        self.assertEqual(status["featureHealth"]["send.text"]["lastStatus"], "pass")

    def test_selftest_file_reread_when_changed(self):
        self.write_selftest("4.2.0.9", overall="fail")
        state = self.state()
        state.weixin_build = {"build": "4.2.0.9"}
        state._weixin_build_live = True
        self.assertEqual(state.status()["selftest"]["overall"], "fail")
        time.sleep(0.02)
        self.write_selftest("4.2.0.9", overall="pass")
        os.utime(self.selftest_path, (time.time() + 5, time.time() + 5))
        self.assertEqual(state.status()["selftest"]["overall"], "pass")


class DetectionBackendTests(P1Base):
    def probe(self, state, session, accounts=True):
        rows = [{"wxid": "wxid_owner0000001"}] if accounts else []
        state._worker = lambda operation, payload=None, timeout=90: {
            "processRunning": True, "accounts": rows, "cachedAccounts": rows, "nativeSession": session}
        state._refresh_connection_state()

    def test_uia_attach_is_connected(self):
        state = self.state(allowLegacyUiWrites=True)
        self.probe(state, {"state": "chat_ui", "detectionBackend": "uia", "markers": ["uia-main-window"]})
        status = state.status()
        self.assertEqual(status["connection"], "connected")
        self.assertTrue(status["nativeUiReady"])
        self.assertIsNone(status["nativeUiReason"])
        self.assertEqual(status["detectionBackend"], "uia")
        self.assertTrue(state.capabilities()["write"]["text"])

    def test_ocr_fallback_never_reports_native_ui_ready(self):
        state = self.state(allowLegacyUiWrites=True)
        self.probe(state, {"state": "chat_ui", "detectionBackend": "ocr-fallback", "ocrWordCount": 12})
        status = state.status()
        self.assertEqual(status["connection"], "profile_cached")
        self.assertTrue(status["receiving"])
        self.assertFalse(status["nativeUiReady"])
        self.assertEqual(status["nativeUiReason"], "ocr_fallback")
        self.assertIn("OCR", status["nativeUiReasonDetail"])
        self.assertEqual(status["detectionBackend"], "ocr-fallback")
        caps = state.capabilities()
        self.assertTrue(caps["api"]["read"])
        for key in ("text", "groups", "pin", "remark", "labels", "mute"):
            self.assertFalse(caps["write"][key], key)
        self.assertIn("ocr_fallback", caps["write"]["reason"])
        self.assertEqual(caps["nativeUiReason"], "ocr_fallback")

    def test_hidden_window_reason_is_explicit(self):
        state = self.state(allowLegacyUiWrites=True)
        state._worker = lambda operation, payload=None, timeout=90: {
            "processRunning": True, "accounts": [], "cachedAccounts": [{"wxid": "wxid_a"}],
            "nativeSession": {"state": "window_unavailable", "windowVisible": False, "markers": []}}
        state._refresh_connection_state()
        status = state.status()
        self.assertEqual(status["connection"], "profile_cached")
        self.assertEqual(status["nativeUiReason"], "window_unavailable")
        self.assertIsNotNone(status["windowSelfHeal"]["windowUnavailableSince"])
        self.assertIn("window_unavailable", state.capabilities()["write"]["reason"])

    def test_legacy_probe_without_session_is_unchanged(self):
        state = self.state()
        state._worker = lambda operation, payload=None, timeout=90: {
            "processRunning": True, "accounts": [{"wxid": "wxid_123456789"}]}
        state._refresh_connection_state()
        self.assertEqual(state.status()["connection"], "connected")


class WindowSelfHealTests(P1Base):
    def hidden_state(self, windows, hidden_for=400, **config):
        state = self.state(**config)
        state.windows = FakeWindows(windows)
        state.phase = "profile_cached"
        state.native_session = {"state": "window_unavailable"}
        state._weixin_main_pid = 4242
        state._ui_unavailable_since = time.monotonic() - hidden_for
        state._ui_unavailable_since_iso = "2026-11-09T00:00:00+00:00"
        return state

    def test_unique_hidden_main_window_gets_one_show_no_activate(self):
        noise = [
            main_window(hwnd=0x2, pid=999),                                  # other process
            main_window(hwnd=0x3, owner=0x1001),                             # owned popup
            main_window(hwnd=0x4, title=""),                                 # untitled Qt helper
            main_window(hwnd=0x5, className="QTrayIconMessageWindowClass"),  # tray helper
            main_window(hwnd=0x6, rect=[0, 0, 300, 380]),                    # small (login-sized)
        ]
        state = self.hidden_state([main_window()] + noise)
        attempt = state._maybe_self_heal_window()
        self.assertEqual(attempt["result"], "posted")
        self.assertEqual(state.windows.shown, [(0x1001, gateway.SW_SHOWMINNOACTIVE)])
        self.assertEqual(state.status()["windowSelfHeal"]["lastOutcome"], "pending")
        # at most once per 10 minutes
        self.assertIsNone(state._maybe_self_heal_window())
        self.assertEqual(len(state.windows.shown), 1)
        state._self_heal_last_monotonic -= 601
        state._maybe_self_heal_window()
        self.assertEqual(len(state.windows.shown), 2)

    def test_outcome_restored_when_next_probe_connects(self):
        state = self.hidden_state([main_window()])
        state._maybe_self_heal_window()
        state._worker = lambda operation, payload=None, timeout=90: {
            "processRunning": True, "accounts": [{"wxid": "wxid_a"}], "cachedAccounts": [{"wxid": "wxid_a"}],
            "nativeSession": {"state": "chat_ui", "detectionBackend": "uia", "windowMinimized": True}}
        state._refresh_connection_state()
        heal = state.status()["windowSelfHeal"]
        self.assertEqual(heal["lastOutcome"], "restored")
        self.assertIsNone(heal["windowUnavailableSince"])
        self.assertEqual(heal["attempts"], 1)

    def test_outcome_no_effect_after_a_minute(self):
        state = self.hidden_state([main_window()])
        state._maybe_self_heal_window()
        state._self_heal_last_monotonic -= 61
        state._worker = lambda operation, payload=None, timeout=90: {
            "processRunning": True, "accounts": [], "cachedAccounts": [{"wxid": "wxid_a"}],
            "nativeSession": {"state": "window_unavailable"}}
        state._refresh_connection_state()
        self.assertEqual(state.status()["windowSelfHeal"]["lastOutcome"], "no_effect")

    def test_ambiguous_or_visible_or_missing_window_is_refused(self):
        for windows, reason in (
            ([main_window(), main_window(hwnd=0x1002)], "main_window_ambiguous"),
            ([main_window(visible=True)], "main_window_already_visible"),
            ([], "main_window_not_found"),
        ):
            state = self.hidden_state(windows)
            attempt = state._maybe_self_heal_window()
            self.assertEqual((attempt["result"], attempt["reason"]), ("refused", reason))
            self.assertEqual(state.windows.shown, [])

    def test_minimized_hidden_window_is_accepted_despite_icon_rect(self):
        state = self.hidden_state([main_window(iconic=True, rect=[-32000, -32000, -31840, -31972])])
        self.assertEqual(state._maybe_self_heal_window()["result"], "posted")

    def test_preconditions_block_any_action(self):
        state = self.hidden_state([main_window()], hidden_for=100)          # not hidden long enough
        self.assertIsNone(state._maybe_self_heal_window())
        state = self.hidden_state([main_window()], windowSelfHeal=False)    # disabled
        self.assertIsNone(state._maybe_self_heal_window())
        state = self.hidden_state([main_window()])
        state.native_session = {"state": "chat_ui", "detectionBackend": "ocr-fallback"}
        self.assertIsNone(state._maybe_self_heal_window())                  # visible-but-OCR case
        state = self.hidden_state([main_window()])
        state.send_in_progress.set()
        self.assertIsNone(state._maybe_self_heal_window())                  # UI write running
        state = self.hidden_state([main_window()])
        state.phase = "connected"
        self.assertIsNone(state._maybe_self_heal_window())
        state = self.hidden_state([main_window()])
        state._weixin_main_pid = None
        attempt = state._maybe_self_heal_window()
        self.assertEqual(attempt["reason"], "weixin_process_not_identified")
        self.assertEqual(state.windows.shown, [])

    def test_interval_cannot_be_configured_below_ten_minutes(self):
        state = self.state(windowSelfHealIntervalSeconds=30, windowSelfHealShowCommand="bogus")
        self.assertEqual(state._self_heal_state["intervalSeconds"], 600)
        self.assertEqual(state._self_heal_state["showCommand"], "showminnoactive")


class WaveOneValueErrorTests(P1Base):
    def test_worker_value_error_is_400_and_outage_stays_503(self):
        state = self.state()
        state.phase = "connected"

        def group_members(group_id):
            if group_id == "bad":
                raise gateway.BridgeWorkerError("ValueError: groupId must be an exact chatroom id",
                                                details={"stage": "validation"})
            raise gateway.BridgeWorkerError("RuntimeError: database locked", details={})

        state.group_members = group_members
        server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        server.app = state
        server.api_key = "k" * 40
        server.read_api_key = "r" * 40
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def get(group):
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_address[1]}/v1/groups/members?groupId={group}",
                    headers={"Authorization": "Bearer " + "r" * 40})
                try:
                    with urllib.request.urlopen(request, timeout=300) as response:
                        return response.status, json.loads(response.read())
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read())

            status, body = get("bad")
            self.assertEqual(status, 400)
            self.assertIn("ValueError: groupId must be an exact chatroom id", body["error"])
            status, body = get("other")
            self.assertEqual(status, 503)
            self.assertIn("database locked", body["error"])
        finally:
            server.shutdown()
            server.server_close()


# -- Review fixes 2026-11-09 ---------------------------------------------------
class ReviewFixBuildPersistenceTests(P1Base):
    def matched_state(self, build="4.2.0.9"):
        dll = self.make_dll(build, build.encode())
        state = self.state()
        state._weixin_main_pid = 4242
        state._weixin_dll_by_pid = {4242: os.path.realpath(dll)}
        return state

    def test_failed_write_is_retried_next_tick_and_tmp_removed(self):
        state = self.matched_state()
        real_write = gateway.write_json_atomic
        calls = []

        def flaky(path, value):
            calls.append(1)
            if len(calls) == 1:
                raise PermissionError(32, "sharing violation")
            return real_write(path, value)

        with mock.patch.object(gateway, "write_json_atomic", flaky):
            state._refresh_weixin_build()
            self.assertFalse(self.build_path.exists())
            self.assertIn("PermissionError", state.status()["weixinBuildInfo"]["error"])
            self.assertFalse(state.status()["weixinBuildInfo"]["persisted"])
            state._refresh_weixin_build()                 # same record -> still retried
            state._refresh_weixin_build()                 # now clean -> no third write
        self.assertEqual(len(calls), 2)
        on_disk = json.loads(self.build_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["build"], "4.2.0.9")
        self.assertIsNone(state.status()["weixinBuildInfo"]["error"])

    def test_write_json_atomic_unlinks_temporary_on_failure(self):
        target = self.state_dir / "x.json"
        with mock.patch.object(gateway.os, "replace", side_effect=PermissionError(32, "busy")):
            with self.assertRaises(OSError):
                gateway.write_json_atomic(target, {"a": 1})
        self.assertEqual(list(self.state_dir.iterdir()), [])

    def test_file_carries_live_and_checked_at_and_is_refreshed(self):
        state = self.matched_state()
        state._refresh_weixin_build()
        first = json.loads(self.build_path.read_text(encoding="utf-8"))
        self.assertTrue(first["live"])
        self.assertIsNotNone(first["checkedAt"])
        writes = []
        real_write = gateway.write_json_atomic
        with mock.patch.object(gateway, "write_json_atomic",
                               lambda path, value: (writes.append(value), real_write(path, value))):
            state._refresh_weixin_build()
            self.assertEqual(writes, [])                  # unchanged and not due
            state._weixin_build_written_monotonic -= gateway.WEIXIN_BUILD_REFRESH_SECONDS + 1
            state._refresh_weixin_build()
            self.assertEqual(len(writes), 1)              # periodic checkedAt refresh
            # Weixin gone: the record stays but is marked not live on disk.
            state._weixin_main_pid = None
            state._refresh_weixin_build()
            self.assertEqual(len(writes), 2)
        on_disk = json.loads(self.build_path.read_text(encoding="utf-8"))
        self.assertFalse(on_disk["live"])
        self.assertEqual(on_disk["build"], "4.2.0.9")
        self.assertEqual(on_disk["dllSha256"], first["dllSha256"])


class ReviewFixOcrFallbackTests(P1Base):
    UIA = {"state": "chat_ui", "detectionBackend": "uia", "markers": ["uia-main-window"]}
    OCR = {"state": "chat_ui", "detectionBackend": "ocr-fallback", "ocrWordCount": 9}

    def probing_state(self):
        state = self.state(allowLegacyUiWrites=True)
        state.probes = 0
        state.session = self.UIA
        rows = [{"wxid": "wxid_owner0000001"}]

        def worker(operation, payload=None, timeout=90):
            if operation == "probe":
                state.probes += 1
                return {"processRunning": True, "accounts": rows, "cachedAccounts": rows,
                        "nativeSession": state.session}
            return {"op": operation}

        state._worker = worker
        return state

    def test_single_ocr_probe_does_not_downgrade_connected(self):
        state = self.probing_state()
        state._refresh_connection_state()
        self.assertEqual(state.phase, "connected")
        state.session = self.OCR
        state._refresh_connection_state()
        self.assertEqual(state.phase, "connected")
        self.assertEqual(state.last_probe_error, "deferred-downgrade-ocr-fallback")
        self.assertEqual(state.status()["nativeSession"]["ocrFallbackStreak"], 1)
        state._refresh_connection_state()
        self.assertEqual(state.phase, "profile_cached")
        self.assertEqual(state.native_ui_reason(), "ocr_fallback")
        self.assertFalse(state.capabilities()["write"]["text"])
        # a UIA attach resets the streak
        state.session = self.UIA
        state._refresh_connection_state()
        self.assertEqual(state.phase, "connected")
        self.assertEqual(state._ocr_fallback_streak, 0)
        state.session = self.OCR
        state._refresh_connection_state()
        self.assertEqual(state.phase, "connected")

    def test_db_hooks_keep_running_under_ocr_fallback_only(self):
        state = self.probing_state()
        state.session = self.OCR
        state._refresh_connection_state()                 # not connected before -> immediate
        self.assertEqual(state.phase, "profile_cached")
        self.assertTrue(state._profile_feed_ready())
        events = getattr(state, "events", None)
        if events is not None:                            # agentx modules present (Windows / combined run)
            self.assertTrue(events.ready())
        indexer = getattr(state, "search_indexer", None)
        if indexer is not None:
            self.assertTrue(indexer.is_connected())
        state.native_session = {"state": "window_unavailable"}
        self.assertFalse(state._profile_feed_ready())     # hidden window: paused, as before P1
        state.phase = "connected"
        self.assertTrue(state._profile_feed_ready())

    def test_reads_do_not_reprobe_under_recent_ocr_fallback(self):
        state = self.probing_state()
        state.session = self.OCR
        state._refresh_connection_state()
        self.assertEqual(state.probes, 1)
        state.self_info()
        state.contacts(None, 5)
        self.assertEqual(state.probes, 1)
        state.last_probe_at -= state.monitor_interval + 1   # old probe -> re-probe as before
        state.self_info()
        self.assertEqual(state.probes, 2)
        # other profile_cached causes keep the pre-P1 re-probe behaviour
        def hidden_worker(operation, payload=None, timeout=90):
            if operation != "probe":
                return {}
            state.probes += 1
            return {"processRunning": True, "accounts": [], "cachedAccounts": [{"wxid": "wxid_a"}],
                    "nativeSession": {"state": "window_unavailable"}}

        state._worker = hidden_worker
        state._refresh_connection_state()
        self.assertEqual(state.native_ui_reason(), "window_unavailable")
        before = state.probes
        state.self_info()
        self.assertEqual(state.probes, before + 1)


class ReviewFixSelftestUnknownBuildTests(P1Base):
    def test_unidentified_running_build_is_stale(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.selftest_path.write_text(json.dumps({
            "schema": 1, "weixinBuild": "4.2.0.9", "overall": "pass", "finishedAt": "f",
            "features": {"send.text": {"status": "pass", "checkedAt": "t", "detail": "ok"}}}), encoding="utf-8")
        state = self.state()
        state.weixin_build = {"build": "4.2.0.9"}
        state._weixin_build_live = False
        summary = state.status()["selftest"]
        self.assertTrue(summary["stale"])
        self.assertIn("unknown", summary["staleReason"])
        self.assertEqual(summary["effectiveOverall"], "unverified")
        self.assertEqual(state.status()["featureHealth"]["send.text"]["status"], "unverified")
        state._weixin_build_live = True
        summary = state.status()["selftest"]
        self.assertFalse(summary["stale"])
        self.assertEqual(summary["effectiveOverall"], "pass")


class ReviewFixErrorMappingTests(unittest.TestCase):
    def test_only_validation_value_errors_are_bad_requests(self):
        err = gateway.BridgeWorkerError
        self.assertTrue(gateway.wave1_worker_bad_request(err("ValueError: groupId must be an exact chatroom id")))
        self.assertTrue(gateway.wave1_worker_bad_request(
            err("ValueError: afterSeq/cursor must be an integer sort_seq", details={"stage": "validation"})))
        for text, details in (
            ("TypeError: 'NoneType' object is not subscriptable", {}),
            ("ValueError: invalid literal for int() with base 10: 'x'", {}),
            ("ValueError: 主密钥必须为 32 字节(64 位 hex)", {}),
            ("ValueError: not enough values to unpack (expected 3, got 2)", {}),
            ("ValueError: anything", {"stage": "worker_result"}),
            ("RuntimeError: database locked", {}),
        ):
            self.assertFalse(gateway.wave1_worker_bad_request(err(text, details=details)), text)


class ReviewFixPublicStatusTests(P1Base):
    def test_unauthenticated_status_hides_details_and_identifiers(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.selftest_path.write_text(json.dumps({
            "schema": 1, "weixinBuild": "4.2.0.9", "overall": "pass",
            "features": {"send.text": {"status": "pass", "checkedAt": "t",
                                       "detail": "filehelper round trip wxid_secret"}}}), encoding="utf-8")
        state = self.state()
        state.weixin_build = {"build": "4.2.0.9", "dllPath": r"C:\\Weixin\\4.2.0.9\\Weixin.dll"}
        state._weixin_build_live = True
        state._self_heal_state["lastAttempt"] = {"at": "t", "pid": 4242, "hwnd": 0x1001,
                                                 "candidates": [{"hwnd": 1}], "result": "posted"}
        public = state.status()
        text = json.dumps(public, ensure_ascii=False)
        self.assertNotIn("wxid_secret", text)
        self.assertNotIn("dllPath", public["weixinBuildInfo"])
        self.assertEqual(public["featureHealth"]["send.text"], {"status": "pass", "checkedAt": "t"})
        self.assertEqual(public["windowSelfHeal"]["lastAttempt"], {"at": "t", "result": "posted"})
        caps = state.capabilities()
        self.assertIn("wxid_secret", caps["featureHealth"]["send.text"]["detail"])
        self.assertIn("4.2.0.9", caps["weixinBuildInfo"]["dllPath"])
        self.assertEqual(caps["windowSelfHeal"]["lastAttempt"]["pid"], 4242)


if __name__ == "__main__":
    unittest.main()
