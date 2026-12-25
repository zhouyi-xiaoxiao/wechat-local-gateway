"""B1 (2026-11-09): probe-time gated accessibility wake in bridge_worker.

Runs on macOS: Windows modules are stubbed.  Never touches a live home.
"""
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from unittest import mock

_LIVE_HOME = pathlib.Path(__file__).resolve().parents[2]
if not os.environ.get("WECHAT_GATEWAY_HOME"):
    os.environ["WECHAT_GATEWAY_HOME"] = tempfile.mkdtemp(prefix="b1-test-home-")
if pathlib.Path(os.environ["WECHAT_GATEWAY_HOME"]).resolve() == _LIVE_HOME:
    raise RuntimeError("refusing to run tests with WECHAT_GATEWAY_HOME set to the live gateway home")

ROOT = pathlib.Path(__file__).resolve().parent
for _candidate in (ROOT.parent / "bridge_worker.py", ROOT.parent / "app" / "bridge_worker.py"):
    if _candidate.exists():
        BRIDGE_TARGET = _candidate
        break
else:
    raise RuntimeError("bridge_worker.py not found next to the tests")
_SPEC = importlib.util.spec_from_file_location("bridge_worker_b1", BRIDGE_TARGET)
bridge = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bridge)


class FakeDriver:
    def __init__(self, result=None, raises=None, tree_after=False):
        self.calls = 0
        self.result = result if result is not None else {"woke": True, "mmuiTree": True, "reason": "", "gate": {"status": "written"}}
        self.raises = raises
        self.tree_after = tree_after

    def wake_accessibility_if_needed(self):
        self.calls += 1
        if self.raises:
            raise self.raises
        return dict(self.result)


class WakeHelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = pathlib.Path(self.tmp.name)
        (home / "state").mkdir()
        self.patches = [
            mock.patch.object(bridge, "ACCESSIBILITY_WAKE_STATE", home / "state" / "accessibility-wake.json"),
            mock.patch.object(bridge, "ACCESSIBILITY_WAKE_DISABLED", home / "state" / "ACCESSIBILITY_WAKE_DISABLED"),
            mock.patch.object(bridge, "BRIDGE_LOCK_PATH", home / "state" / "bridge-worker.lock"),
        ]
        for p in self.patches:
            p.start()
        self.home = home

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def state(self):
        return json.loads(bridge.ACCESSIBILITY_WAKE_STATE.read_text(encoding="utf-8"))

    def test_disabled_flag_never_calls_driver(self):
        bridge.ACCESSIBILITY_WAKE_DISABLED.write_text("x")
        d = FakeDriver()
        out = bridge._probe_accessibility_wake(d, 100, now=1000)
        self.assertEqual(out, {"attempted": False, "reason": "disabled"})
        self.assertEqual(d.calls, 0)
        self.assertFalse(bridge.ACCESSIBILITY_WAKE_STATE.exists())

    def test_driver_without_gate_entry_point(self):
        out = bridge._probe_accessibility_wake(object(), 100, now=1000)
        self.assertEqual(out["reason"], "driver_without_gate")
        self.assertFalse(out["attempted"])

    def test_first_attempt_records_state(self):
        d = FakeDriver()
        out = bridge._probe_accessibility_wake(d, 100, now=1000)
        self.assertTrue(out["attempted"])
        self.assertTrue(out["mmuiTree"])
        self.assertEqual(d.calls, 1)
        st = self.state()
        self.assertEqual(st["pid"], 100)
        self.assertEqual(st["at"], 1000)
        self.assertTrue(st["result"]["woke"])

    def test_throttled_for_same_pid_then_retries_after_interval(self):
        interval = bridge.ACCESSIBILITY_WAKE_INTERVAL
        d = FakeDriver(result={"woke": False, "mmuiTree": False, "reason": "scan_ambiguous"})
        bridge._probe_accessibility_wake(d, 100, now=1000)
        for age in (0, interval / 2, interval - 0.1):
            out = bridge._probe_accessibility_wake(d, 100, now=1000 + age)
            self.assertEqual((out["attempted"], out["reason"]), (False, "throttled"), age)
            self.assertEqual(out["last"]["reason"], "scan_ambiguous")
        self.assertEqual(d.calls, 1)
        out = bridge._probe_accessibility_wake(d, 100, now=1000 + interval)
        self.assertTrue(out["attempted"])
        self.assertEqual(d.calls, 2)

    def test_interval_retries_before_weixin_drops_the_tree_again(self):
        """Weixin 4.2.0.13 drops the mmui tree about 30 s after a wake (2026-11-12): a longer
        interval would leave the gateway without a readable window until the next attempt."""
        self.assertGreater(bridge.ACCESSIBILITY_WAKE_INTERVAL, 0)
        self.assertLess(bridge.ACCESSIBILITY_WAKE_INTERVAL, 30)

    def test_new_pid_is_not_throttled(self):
        d = FakeDriver()
        bridge._probe_accessibility_wake(d, 100, now=1000)
        out = bridge._probe_accessibility_wake(d, 200, now=1001)
        self.assertTrue(out["attempted"])
        self.assertEqual(d.calls, 2)

    def test_clock_going_backwards_is_not_throttled(self):
        d = FakeDriver()
        bridge._probe_accessibility_wake(d, 100, now=5000)
        out = bridge._probe_accessibility_wake(d, 100, now=10)
        self.assertTrue(out["attempted"])

    def test_busy_bridge_lock_skips_without_calling_driver(self):
        @contextmanager
        def busy(timeout=0):
            raise TimeoutError("busy")
            yield  # pragma: no cover

        d = FakeDriver()
        with mock.patch.object(bridge, "exclusive_bridge_lock", busy):
            out = bridge._probe_accessibility_wake(d, 100, now=1000)
        self.assertEqual(out, {"attempted": False, "reason": "bridge_busy"})
        self.assertEqual(d.calls, 0)
        self.assertFalse(bridge.ACCESSIBILITY_WAKE_STATE.exists())

    def test_driver_exception_is_contained_and_recorded(self):
        d = FakeDriver(raises=RuntimeError("boom"))
        out = bridge._probe_accessibility_wake(d, 100, now=1000)
        self.assertTrue(out["attempted"])
        self.assertFalse(out["woke"])
        self.assertIn("boom", out["reason"])
        self.assertIn("boom", self.state()["result"]["reason"])
        # throttled afterwards: a crashing wake is not retried every probe
        self.assertEqual(bridge._probe_accessibility_wake(d, 100, now=1001)["reason"], "throttled")

    def test_marker_written_before_driver_runs(self):
        seen = {}

        class Peek(FakeDriver):
            def wake_accessibility_if_needed(inner):
                seen["state"] = json.loads(bridge.ACCESSIBILITY_WAKE_STATE.read_text(encoding="utf-8"))
                return super().wake_accessibility_if_needed()

        bridge._probe_accessibility_wake(Peek(), 100, now=1000)
        self.assertEqual(seen["state"]["result"]["reason"], "started")

    def test_lock_is_released_after_wake(self):
        bridge._probe_accessibility_wake(FakeDriver(), 100, now=1000)
        self.assertEqual(bridge._BRIDGE_LOCK_DEPTH, 0)
        with bridge.exclusive_bridge_lock(timeout=0.5):
            pass


class _Ctl:
    def __init__(self, hwnd):
        self.NativeWindowHandle = hwnd


class DetectNativeSessionWakeTests(unittest.TestCase):
    """detect_native_session wiring with every Windows module stubbed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = pathlib.Path(self.tmp.name)
        (home / "state").mkdir()
        self.patches = [
            mock.patch.object(bridge, "ACCESSIBILITY_WAKE_STATE", home / "state" / "accessibility-wake.json"),
            mock.patch.object(bridge, "ACCESSIBILITY_WAKE_DISABLED", home / "state" / "ACCESSIBILITY_WAKE_DISABLED"),
            mock.patch.object(bridge, "BRIDGE_LOCK_PATH", home / "state" / "bridge-worker.lock"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _modules(self, driver_cls, ocr_words=("聊天",)):
        win32gui = types.ModuleType("win32gui")
        win32gui.IsWindowVisible = lambda h: True
        win32gui.GetWindowRect = lambda h: (0, 0, 800, 600)
        win32gui.IsIconic = lambda h: False
        win32gui.EnumWindows = lambda cb, extra: cb(555, extra)
        win32process = types.ModuleType("win32process")
        win32process.GetWindowThreadProcessId = lambda h: (1, 4242)
        psutil = types.ModuleType("psutil")

        class Proc:
            def __init__(self, pid):
                pass

            def name(self):
                return "Weixin.exe"

        psutil.Process = Proc
        uia = types.ModuleType("wechatauto.uia_driver")
        uia.WeChatUIA = driver_cls
        wechatauto = types.ModuleType("wechatauto")
        wechatauto.__path__ = []
        guia = types.ModuleType("wechatauto.guia")

        class ScreenOCR:
            @staticmethod
            def recognize(image):
                return [(w,) for w in ocr_words]

        guia.ScreenOCR = ScreenOCR
        pil = types.ModuleType("PIL")
        pil.__path__ = []
        grab = types.ModuleType("PIL.ImageGrab")
        grab.grab = lambda **kw: object()
        pil.ImageGrab = grab
        ctypes_windll = types.SimpleNamespace(shcore=types.SimpleNamespace(SetProcessDpiAwareness=lambda v: None))
        return {
            "win32gui": win32gui, "win32process": win32process, "psutil": psutil,
            "wechatauto": wechatauto, "wechatauto.uia_driver": uia, "wechatauto.guia": guia,
            "PIL": pil, "PIL.ImageGrab": grab,
        }, ctypes_windll

    def _run(self, driver_cls, **kw):
        mods, windll = self._modules(driver_cls, **kw)
        import ctypes
        with mock.patch.dict(sys.modules, mods), mock.patch.object(ctypes, "windll", windll, create=True):
            return bridge.detect_native_session()

    def test_wake_heals_tree_and_reports_uia(self):
        class Driver:
            woke = False

            def __init__(self, timeout=0):
                pass

            def _find_main(self):
                return _Ctl(777) if Driver.woke else None

            def _login_window(self):
                return None

            def wake_accessibility_if_needed(self):
                Driver.woke = True
                return {"woke": True, "mmuiTree": True, "reason": "", "gate": {"status": "written"}}

        out = self._run(Driver)
        self.assertEqual(out["state"], "chat_ui")
        self.assertEqual(out["detectionBackend"], "uia")
        self.assertEqual(out["hwnd"], 777)
        self.assertTrue(out["accessibilityWake"]["attempted"])
        self.assertIn("accessibility-wake", out["markers"])
        st = json.loads(bridge.ACCESSIBILITY_WAKE_STATE.read_text(encoding="utf-8"))
        self.assertEqual(st["pid"], 4242)

    def test_refused_wake_falls_back_to_ocr_with_reason(self):
        class Driver:
            def __init__(self, timeout=0):
                pass

            def _find_main(self):
                return None

            def _login_window(self):
                return None

            def wake_accessibility_if_needed(self):
                return {"woke": False, "mmuiTree": False, "reason": "scan_ambiguous", "gate": None}

        out = self._run(Driver)
        self.assertEqual(out["detectionBackend"], "ocr-fallback")
        self.assertEqual(out["accessibilityWake"]["reason"], "scan_ambiguous")

    def test_login_window_never_wakes(self):
        class Driver:
            calls = 0

            def __init__(self, timeout=0):
                pass

            def _find_main(self):
                return None

            def _login_window(self):
                return _Ctl(9)

            def wake_accessibility_if_needed(self):
                Driver.calls += 1
                return {}

        out = self._run(Driver)
        self.assertEqual(out["state"], "awaiting_scan")
        self.assertEqual(Driver.calls, 0)
        self.assertFalse(bridge.ACCESSIBILITY_WAKE_STATE.exists())

    def test_tree_present_never_wakes(self):
        class Driver:
            calls = 0

            def __init__(self, timeout=0):
                pass

            def _find_main(self):
                return _Ctl(5)

            def _login_window(self):
                return None

            def wake_accessibility_if_needed(self):
                Driver.calls += 1
                return {}

        out = self._run(Driver)
        self.assertEqual(out["detectionBackend"], "uia")
        self.assertNotIn("accessibilityWake", out)
        self.assertEqual(Driver.calls, 0)

    def test_driver_without_gate_keeps_old_behaviour(self):
        class Driver:
            def __init__(self, timeout=0):
                pass

            def _find_main(self):
                return None

            def _login_window(self):
                return None

        out = self._run(Driver)
        self.assertEqual(out["detectionBackend"], "ocr-fallback")
        self.assertEqual(out["accessibilityWake"]["reason"], "driver_without_gate")


if __name__ == "__main__":
    unittest.main()
