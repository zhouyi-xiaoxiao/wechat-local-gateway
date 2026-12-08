"""2026-11-09: Weixin 4.2.0.9 folds pinned chats under one "N个置顶" cell.

A bridge send expands the fold for a pinned group whose cell is folded away
and folds back only as its very last UI step (folding back closes a folded
chat).  Windows modules are stubbed; never touches a live home.
"""
import importlib.util
import os
import pathlib
import sys
import tempfile
import types
import unittest
from contextlib import ExitStack
from unittest import mock

_LIVE_HOME = pathlib.Path(__file__).resolve().parents[2]
if not os.environ.get("WECHAT_GATEWAY_HOME"):
    os.environ["WECHAT_GATEWAY_HOME"] = tempfile.mkdtemp(prefix="fold-test-home-")
if pathlib.Path(os.environ["WECHAT_GATEWAY_HOME"]).resolve() == _LIVE_HOME:
    raise RuntimeError("refusing to run tests with WECHAT_GATEWAY_HOME set to the live gateway home")

ROOT = pathlib.Path(__file__).resolve().parent
for _candidate in (ROOT.parent / "bridge_worker.py", ROOT.parent / "app" / "bridge_worker.py"):
    if _candidate.exists():
        BRIDGE_TARGET = _candidate
        break
else:
    raise RuntimeError("bridge_worker.py not found next to the tests")
_SPEC = importlib.util.spec_from_file_location("bridge_worker_fold", BRIDGE_TARGET)
bridge = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bridge)

FOLD = "<fold>"


class Rect:
    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom


class World:
    """pinned: all pinned titles; shown: pinned titles visible while folded."""

    def __init__(self, pinned, shown, unpinned, chat="文件传输助手", expanded=False):
        self.pinned, self.shown, self.unpinned = list(pinned), list(shown), list(unpinned)
        self.chat, self.expanded, self.offset = chat, expanded, 0
        self.clicks, self.fold_clicks = [], 0
        self.swallow = 0  # number of upcoming fold clicks Weixin swallows

    def rows(self):
        top = self.pinned if self.expanded else self.shown
        return top + [FOLD] + self.unpinned

    def click(self, control):
        if control.Name == "" and control.ClassName == bridge.STICKY_FOLD_CLASS:
            self.fold_clicks += 1
            if self.swallow:
                self.swallow -= 1
                return
            self.expanded = not self.expanded
            if not self.expanded and self.chat in self.pinned and self.chat not in self.shown:
                self.chat = None  # 4.2.0.9: folding back closes a folded chat
            return
        self.clicks.append(control.Name.splitlines()[0])
        self.chat = control.Name.splitlines()[0]

    def wheel(self, hwnd, x, y, direction):
        self.offset = min(max(0, self.offset + direction), max(0, len(self.rows()) - 5))


def fixture(world):
    height = 130

    class Cell:
        def __init__(self, index, title):
            fold = title == FOLD
            self.ClassName = bridge.STICKY_FOLD_CLASS if fold else "mmui::ChatSessionCell"
            self.Name = "" if fold else title + "\n12:00"
            self.AutomationId = "fold" if fold else "session_item_" + title
            top = 160 + (index - world.offset) * height
            self.BoundingRectangle = Rect(134, top, 854, top + height)

    class SessionList:
        BoundingRectangle = Rect(134, 160, 854, 160 + 5 * height)

        def Exists(self, *args):
            return True

        def GetChildren(self):
            rows = world.rows()
            first, last = max(0, world.offset - 1), min(len(rows), world.offset + 6)
            return [Cell(i, rows[i]) for i in range(first, last)]

    class Window:
        NativeWindowHandle = 555

        def ListControl(self, **kwargs):
            return SessionList()

    class Input:
        @property
        def Name(self):
            return world.chat or ""

    class Driver:
        def _chat_input(self, window):
            return Input() if world.chat else None

    patches = [
        mock.patch.object(bridge, "STICKY_FOLD_MARKER",
                          pathlib.Path(tempfile.mkdtemp(prefix="fold-marker-")) / "m.json"),
        mock.patch.object(bridge, "_post_control_click", side_effect=world.click),
        mock.patch.object(bridge, "_post_wheel", side_effect=world.wheel),
        mock.patch.object(bridge, "_is_chat_session_list", return_value=True),
        mock.patch.object(bridge.time, "sleep", return_value=None),
    ]
    return Driver(), Window(), patches


def group(title, pinned, total=5):
    return {"query": "1@chatroom", "expectedName": title, "isGroup": True, "groupTitle": title,
            "memberNames": ["A", "B"], "alwaysSearch": True, "pinned": pinned,
            "pinnedTotal": total if pinned else None}


PINNED = ["文件传输助手", "1周八", "家人甲", "示例家庭群🫶", "1吴九"]
SHOWN = ["文件传输助手", "1周八"]
UNPINNED = ["某州-互助群", "服务号", "海外群", "郑十", "某城A", "某城B", "公众号"]


class FoldNavigationTests(unittest.TestCase):
    def run_open(self, world, target, nav):
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            opened = bridge._open_chat_window_message(driver, window, target, nav)
            return opened, driver, window, patches

    def test_folded_pinned_group_is_expanded_opened_and_folded_back_last(self):
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            self.assertTrue(bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav))
            self.assertEqual(world.chat, "示例家庭群🫶")
            self.assertTrue(world.expanded)
            self.assertEqual(nav["stickyFold"], {"foldedAbove": 2, "pinnedTotal": 5, "clicked": True,
                                                 "expanded": True, "expandedAbove": None})
            bridge._fold_back(window, nav)
            self.assertFalse(world.expanded)
            self.assertTrue(nav["stickyFold"]["restored"])
            self.assertEqual(world.fold_clicks, 2)
            bridge._fold_back(window, nav)  # idempotent
            self.assertEqual(world.fold_clicks, 2)
        self.assertEqual(world.clicks, ["示例家庭群🫶"])

    def test_without_nav_the_fold_is_never_touched(self):
        world = World(PINNED, SHOWN, UNPINNED)
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            with self.assertRaises(RuntimeError):
                bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True))
        self.assertEqual(world.fold_clicks, 0)
        self.assertEqual(world.clicks, [])

    def test_unpinned_group_never_expands(self):
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            self.assertTrue(bridge._open_chat_window_message(driver, window, group("郑十", False), nav))
            bridge._fold_back(window, nav)
        self.assertEqual(world.fold_clicks, 0)
        self.assertNotIn("stickyFold", nav)

    def test_pinned_group_already_shown_above_the_fold_is_not_expanded(self):
        world = World(PINNED, SHOWN + ["示例家庭群🫶"], UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            self.assertTrue(bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav))
        self.assertEqual(world.fold_clicks, 0)

    def test_already_expanded_list_is_not_toggled(self):
        world = World(PINNED, SHOWN, UNPINNED, expanded=True)
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            self.assertTrue(bridge._open_chat_window_message(driver, window, group("1吴九", True), nav))
        self.assertEqual(world.fold_clicks, 0)
        self.assertTrue(world.expanded)

    def test_group_already_open_needs_no_fold(self):
        world = World(PINNED, SHOWN, UNPINNED, chat="示例家庭群🫶")
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            self.assertFalse(bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav))
        self.assertEqual(world.fold_clicks, 0)

    def test_missing_pinned_group_still_refuses_and_folds_back(self):
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            with self.assertRaises(RuntimeError):
                bridge._open_chat_window_message(driver, window, group("不存在的群", True), nav)
            self.assertTrue(world.expanded)
            bridge._fold_back(window, nav)
        self.assertFalse(world.expanded)
        self.assertEqual(world.clicks, [])

    def test_swallowed_expand_click_is_not_recorded_and_never_inverts_the_fold(self):
        world = World(PINNED, SHOWN, UNPINNED)
        world.swallow = 1
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            with self.assertRaises(RuntimeError):
                bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav)
            self.assertFalse(nav["stickyFold"]["expanded"])
            bridge._fold_back(window, nav)
        self.assertFalse(world.expanded)  # still the owner's folded layout
        self.assertTrue(nav["stickyFold"]["restored"])
        self.assertEqual(world.fold_clicks, 1)

    def test_swallowed_fold_back_click_is_retried_once(self):
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav)
            world.swallow = 1
            bridge._fold_back(window, nav)
        self.assertFalse(world.expanded)
        self.assertTrue(nav["stickyFold"]["restored"])
        self.assertEqual(world.fold_clicks, 3)

    def test_fold_back_that_never_takes_reports_not_restored(self):
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav)
            world.swallow = 5
            bridge._fold_back(window, nav)
        self.assertTrue(world.expanded)
        self.assertFalse(nav["stickyFold"]["restored"])
        self.assertIn("not seen", nav["stickyFold"]["error"])

    def test_new_message_changing_the_folded_layout_is_still_folded(self):
        # live 2026-11-09: a pinned group got a message while the list was
        # expanded, so three (not two) pinned chats show above the folded fold.
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav)
            world.shown = SHOWN + ["1吴九"]
            bridge._fold_back(window, nav)
        self.assertFalse(world.expanded)
        self.assertTrue(nav["stickyFold"]["restored"])
        self.assertEqual(world.fold_clicks, 2)  # never toggled a third time

    def test_cell_is_located_again_after_the_list_settles(self):
        world = World(PINNED, SHOWN, UNPINNED, expanded=True)
        driver, window, patches = fixture(world)
        moved = {"done": False}
        real_settle = bridge._settle_session_list

        def settle_and_reorder(session_list, timeout=1.5):
            if not moved["done"]:
                moved["done"] = True
                world.pinned.remove("示例家庭群🫶")
                world.pinned.insert(0, "示例家庭群🫶")  # a new message moved it to the top
            return real_settle(session_list, timeout)

        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(mock.patch.object(bridge, "_settle_session_list", side_effect=settle_and_reorder))
            self.assertTrue(bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), {}))
        self.assertEqual(world.clicks, ["示例家庭群🫶"])
        self.assertEqual(world.chat, "示例家庭群🫶")

    def test_owner_expanded_list_with_fold_in_view_is_never_clicked(self):
        pinned = ["文件传输助手", "1周八", "家人甲"]
        world = World(pinned, pinned[:2], UNPINNED, expanded=True)
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            with self.assertRaises(RuntimeError):
                bridge._open_chat_window_message(driver, window, group("不在置顶的群", True, total=3), nav)
            bridge._fold_back(window, nav)
        self.assertEqual(world.fold_clicks, 0)
        self.assertTrue(world.expanded)
        self.assertNotIn("stickyFold", nav)

    def test_swallowed_click_plus_new_message_is_not_taken_for_an_expansion(self):
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        real = bridge._click_sticky_fold

        def swallowed_then_message(*a, **k):
            world.swallow = 1
            out = real(*a, **k)
            world.shown = SHOWN + ["1吴九"]  # a pinned chat got a message meanwhile
            return out

        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(mock.patch.object(bridge, "_click_sticky_fold", side_effect=swallowed_then_message))
            with self.assertRaises(RuntimeError):
                bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav)
        self.assertFalse(nav["stickyFold"]["expanded"])
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            bridge._fold_back(window, nav)
        # A change the total does not explain is "unknown": never clicked, and
        # reported as not restored (fail-safe) although the list is still folded.
        self.assertFalse(world.expanded)
        self.assertIsNone(nav["stickyFold"]["expanded"])
        self.assertFalse(nav["stickyFold"]["restored"])
        self.assertEqual(world.fold_clicks, 1)

    def test_unknown_pinned_total_never_clicks(self):
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        target = dict(group("示例家庭群🫶", True), pinnedTotal=None)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            with self.assertRaises(RuntimeError):
                bridge._open_chat_window_message(driver, window, target, nav)
        self.assertEqual(world.fold_clicks, 0)

    def test_measurement_error_after_click_then_fold_back_from_fresh_state(self):
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        real = bridge._fold_state_at_top
        calls = {"n": 0}

        def flaky(*a, **k):
            calls["n"] += 1
            if calls["n"] == 2:
                return bridge.FOLD_UNKNOWN, None  # e.g. a UIA read failed after the click
            return real(*a, **k)

        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            with mock.patch.object(bridge, "_fold_state_at_top", side_effect=flaky):
                bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav)
            self.assertIsNone(nav["stickyFold"]["expanded"])
            bridge._fold_back(window, nav)
        self.assertFalse(world.expanded)
        self.assertTrue(nav["stickyFold"]["restored"])
        self.assertEqual(world.fold_clicks, 2)

    def test_chat_open_after_fold_back_is_recorded(self):
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav)
            bridge._fold_back(window, nav, driver)
        self.assertFalse(nav["stickyFold"]["chatOpenAfter"])  # the folded group was closed

    def test_list_that_never_settles_is_not_clicked(self):
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(mock.patch.object(bridge, "_settle_session_list", return_value=False))
            with self.assertRaises(RuntimeError):
                bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav)
        self.assertEqual(world.fold_clicks, 0)
        self.assertEqual(world.clicks, [])

    def test_deadline_race_never_reports_a_swallowed_fold_back_as_restored(self):
        # Review r4 (high): the post-click measurement must happen at the settled
        # top with its own budget.  Sweep a virtual clock where every list read
        # costs time and the fold-back click is swallowed.
        for cost in (0.0, 0.3, 0.5, 0.76, 0.85, 0.93, 1.2):
            world = World(PINNED, SHOWN, UNPINNED)
            nav = {}
            driver, window, patches = fixture(world)
            clock = {"t": 1000.0}

            def mono():
                return clock["t"]

            def sleep(seconds):
                clock["t"] += seconds

            class Costly:
                def __init__(self, inner):
                    self.inner = inner

            with ExitStack() as stack:
                for p in patches[:-1]:  # replace the plain sleep patch
                    stack.enter_context(p)
                stack.enter_context(mock.patch.object(bridge.time, "sleep", side_effect=sleep))
                stack.enter_context(mock.patch.object(bridge.time, "monotonic", side_effect=mono))
                real_sig = bridge._list_signature

                def costly_sig(session_list):
                    clock["t"] += cost
                    return real_sig(session_list)

                stack.enter_context(mock.patch.object(bridge, "_list_signature", side_effect=costly_sig))
                bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav)
                world.swallow = 1
                bridge._fold_back(window, nav)
            self.assertFalse(nav["stickyFold"].get("restored") is True and world.expanded, (cost, nav))

    def test_marker_written_on_expand_and_removed_after_verified_fold_back(self):
        world = World(PINNED, SHOWN, UNPINNED)
        nav = {}
        driver, window, patches = fixture(world)
        with tempfile.TemporaryDirectory() as d:
            marker = pathlib.Path(d) / "sticky-fold-expanded.json"
            with ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                stack.enter_context(mock.patch.object(bridge, "STICKY_FOLD_MARKER", marker))
                bridge._open_chat_window_message(driver, window, group("示例家庭群🫶", True), nav)
                self.assertTrue(marker.exists())
                bridge._fold_back(window, nav)
                self.assertFalse(marker.exists())

    def test_pinned_group_without_session_row_never_expands(self):
        world = World(PINNED, SHOWN, UNPINNED)
        driver, window, patches = fixture(world)
        target = dict(group("示例家庭群🫶", True), hasSession=False)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            with self.assertRaises(RuntimeError):
                bridge._open_chat_window_message(driver, window, target, {})
        self.assertEqual(world.fold_clicks, 0)

    def test_fold_back_never_raises(self):
        nav = {"stickyFold": {"expanded": True, "clicked": True}}

        class Window:
            NativeWindowHandle = 1

            def ListControl(self, **kwargs):
                raise RuntimeError("uia gone")

        with mock.patch.object(bridge.time, "sleep", return_value=None):
            bridge._fold_back(Window(), nav)
        self.assertFalse(nav["stickyFold"]["restored"])


def _send_text(target, *, input_name, probe_only, open_side_effect, fold_back):
    """background_send_text with every Windows piece stubbed (like test_bridge_worker_p3)."""
    events = []

    class Reader:
        Value = ""

    reader = Reader()

    class Writer:
        def SetValue(self, value):
            events.append(("set", value))
            reader.Value = value

    class Input:
        Name = input_name

        def GetLegacyIAccessiblePattern(self):
            return Writer()

        def GetValuePattern(self):
            return reader

    class Window:
        NativeWindowHandle = 123

    class Driver:
        _win = None

        def _find_main(self):
            return Window()

        def _chat_input(self, window):
            return Input()

    win32gui = types.ModuleType("win32gui")
    win32gui.GetForegroundWindow = lambda: 77
    uia_driver = types.ModuleType("wechatauto.uia_driver")
    uia_driver.WeChatUIA = lambda timeout=5: Driver()

    def post_enter(hwnd):
        events.append(("enter", hwnd))
        reader.Value = ""

    patches = [
        mock.patch.dict(sys.modules, {"win32gui": win32gui, "wechatauto.uia_driver": uia_driver}),
        mock.patch.object(bridge, "detect_native_session", return_value={"state": "chat_ui"}),
        mock.patch.object(bridge, "_open_chat_window_message", side_effect=open_side_effect),
        mock.patch.object(bridge, "_fold_back", side_effect=fold_back),
        mock.patch.object(bridge, "_post_enter", side_effect=post_enter),
        mock.patch.object(bridge, "_post_window_click", side_effect=lambda hwnd, c: events.append(("click", hwnd))),
        mock.patch.object(bridge, "_restore_foreground", side_effect=lambda hwnd: events.append(("restore_fg", hwnd))),
        mock.patch.object(bridge.time, "sleep", return_value=None),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        return bridge.background_send_text(target, "" if probe_only else "hello", probe_only=probe_only), events


class SendPathFoldBackTests(unittest.TestCase):
    """background_send_text folds back in its finally, after everything else."""

    def spies(self, order):
        def fake_open(driver, window, target, nav=None):
            order.append("open")
            self.assertIsNotNone(nav)
            nav["stickyFold"] = {"expanded": True}
            return True

        def fake_fold_back(window, nav, driver=None):
            order.append("fold_back")
            if nav.get("stickyFold"):
                nav["stickyFold"]["restored"] = True
        return fake_open, fake_fold_back

    def test_probe_only_folds_back_last_and_reports_it(self):
        order = []
        fake_open, fake_fold_back = self.spies(order)
        target = group("示例家庭群🫶", True)
        result, events = _send_text(target, input_name="示例家庭群🫶", probe_only=True,
                                    open_side_effect=fake_open, fold_back=fake_fold_back)
        self.assertEqual(order, ["open", "fold_back"])
        self.assertEqual(events[-1][0], "restore_fg")
        self.assertEqual(result["timings"]["stickyFold"], {"expanded": True, "restored": True})

    def test_wrong_chat_refusal_still_folds_back(self):
        order = []
        fake_open, fake_fold_back = self.spies(order)
        with self.assertRaises(bridge.SendOperationError) as raised:
            _send_text(group("示例家庭群🫶", True), input_name="别的群", probe_only=False,
                       open_side_effect=fake_open, fold_back=fake_fold_back)
        self.assertFalse(raised.exception.dispatch_attempted)
        self.assertEqual(order, ["open", "fold_back"])


class PreflightFoldCheckTests(unittest.TestCase):
    """send_text_preflight fails (unsafe_state) when its probe left the fold expanded."""

    def run_preflight(self, fold, raises=None):
        class DB:
            pass

        def fake_send(target, text, probe_only=False):
            bridge._LAST_STICKY_FOLD = fold
            if raises:
                raise raises
            return {"probeOnly": True, "chatNavigationRequired": True, "draftEmpty": True}

        with mock.patch.object(bridge, "resolve_send_target", return_value=group("示例家庭群🫶", True)), \
                mock.patch.object(bridge, "_session_unread", return_value=0), \
                mock.patch.object(bridge, "_writes_block_reason", return_value=None), \
                mock.patch.object(bridge, "background_send_text", side_effect=fake_send):
            return bridge.send_text_preflight(DB(), {"receiver": "9@chatroom"})

    def test_restored_fold_passes_with_check(self):
        r = self.run_preflight({"expanded": True, "clicked": True, "restored": True})
        self.assertEqual((r["ok"], r["stage"]), (True, "done"))
        self.assertTrue({c["name"]: c["ok"] for c in r["checks"]}["foldRestored"])

    def test_unrestored_fold_is_unsafe(self):
        r = self.run_preflight({"expanded": True, "clicked": True, "restored": False, "error": "x"})
        self.assertEqual((r["ok"], r["stage"]), (False, "unsafe_state"))

    def test_unrestored_fold_after_refusal_is_unsafe(self):
        r = self.run_preflight({"expanded": True, "clicked": True, "restored": False},
                               raises=bridge.SendOperationError("wrong chat", stage="target_verify"))
        self.assertEqual(r["stage"], "unsafe_state")

    def test_no_fold_touched_keeps_old_shape(self):
        r = self.run_preflight(None)
        self.assertEqual((r["ok"], r["stage"]), (True, "done"))
        self.assertNotIn("foldRestored", [c["name"] for c in r["checks"]])


class PinnedFlagResolveTests(unittest.TestCase):
    def profile(self, directory, flag_column=True, flag=0x800):
        import sqlite3
        path = pathlib.Path(directory) / "contact.db"
        conn = sqlite3.connect(path)
        cols = "id INTEGER PRIMARY KEY, username TEXT, alias TEXT, nick_name TEXT, remark TEXT"
        conn.execute(f"CREATE TABLE contact({cols}{', flag INTEGER' if flag_column else ''})")
        conn.execute("CREATE TABLE chat_room(id INTEGER PRIMARY KEY, username TEXT, owner TEXT)")
        conn.execute("CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER)")
        ids = {}
        for username, nick in (("wxid_me", "Me"), ("wxid_a", "甲"), ("9@chatroom", "示例家庭群🫶")):
            if flag_column:
                cur = conn.execute("INSERT INTO contact(username, alias, nick_name, remark, flag) VALUES(?,?,?,?,?)",
                                   (username, "", nick, "", flag if username.endswith("@chatroom") else 0))
            else:
                cur = conn.execute("INSERT INTO contact(username, alias, nick_name, remark) VALUES(?,?,?,?)",
                                   (username, "", nick, ""))
            ids[username] = cur.lastrowid
        room = conn.execute("INSERT INTO chat_room(username, owner) VALUES('9@chatroom', '')").lastrowid
        for member in ("wxid_me", "wxid_a"):
            conn.execute("INSERT INTO chatroom_member VALUES(?, ?)", (room, ids[member]))
        conn.commit()
        conn.close()

        class FakeDB:
            unkeyed = []
            _db_files = [("contact/contact.db", str(path), None)]

            def get_self_info(self):
                return {"username": "wxid_me"}

            def _open(self, rel):
                c = sqlite3.connect(path)
                c.row_factory = sqlite3.Row
                return c
        return FakeDB()

    def test_pinned_flag_is_read(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(bridge.resolve_send_target(self.profile(d), "9@chatroom")["pinned"])
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(bridge.resolve_send_target(self.profile(d, flag=0), "9@chatroom")["pinned"])

    def test_missing_flag_column_is_not_pinned_and_still_resolves(self):
        with tempfile.TemporaryDirectory() as d:
            target = bridge.resolve_send_target(self.profile(d, flag_column=False), "9@chatroom")
        self.assertFalse(target["pinned"])
        self.assertEqual(target["groupTitle"], "示例家庭群🫶")


if __name__ == "__main__":
    unittest.main()
