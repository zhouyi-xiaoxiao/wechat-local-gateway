import importlib.util
import hashlib
import json
from datetime import datetime, timezone
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
import uuid
from contextlib import ExitStack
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
TARGET = ROOT / "MODIFIED_FILE.py"
if not TARGET.exists():
    TARGET = ROOT.parent / "gateway.py"
SPEC = importlib.util.spec_from_file_location("gateway_v4", TARGET)
gateway = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gateway)

BRIDGE_TARGET = ROOT.parent / "bridge_worker.py"
BRIDGE_SPEC = importlib.util.spec_from_file_location("bridge_worker_v4", BRIDGE_TARGET)
bridge = importlib.util.module_from_spec(BRIDGE_SPEC)
BRIDGE_SPEC.loader.exec_module(bridge)

OWNER_WXID = "wxid_owner0000001"
WAIT = 30  # seconds to wait for something that must happen; only a slow machine gets near it


def text_sha(text):
    """X-Text-SHA256 a client sends: sha256 of the canonical UTF-8 text.

    Computed independently of gateway.text_sha256 (CRLF -> LF, trailing
    newlines dropped, as canonical_text does for these fixtures) so a change
    in the gateway's canonicalisation still fails the tests.
    """
    canonical = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()



def typed_sha(payload):
    """What the bridge reports back: the UTF-8 hash of the text it typed.

    _run_send refuses a worker result whose textSha256/inputSha256 differs
    from the request (worker_encoding_gate, treated as dispatched).
    """
    return {"textSha256": text_sha(payload["text"])}


class GatewayV4Tests(unittest.TestCase):
    def test_legacy_outbox_migration_only_expires_stale_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "archive.sqlite3"
            db = sqlite3.connect(path)
            db.execute(
                "CREATE TABLE outbound_requests (idempotency_key TEXT PRIMARY KEY, "
                "receiver TEXT NOT NULL, body_sha256 TEXT NOT NULL, status TEXT NOT NULL, "
                "result_code INTEGER, created_at TEXT NOT NULL, completed_at TEXT)"
            )
            current = datetime.now(timezone.utc).isoformat()
            rows = [
                ("legacy-sent", "filehelper", "x", "sent", 0, current, current),
                ("legacy-failed", "filehelper", "x", "failed", 1, current, current),
                ("fresh-pending", "filehelper", "x", "pending", None, current, None),
                ("stale-pending", "filehelper", "x", "pending", None, "2000-01-01T00:00:00+00:00", None),
            ]
            db.executemany("INSERT INTO outbound_requests VALUES(?,?,?,?,?,?,?)", rows)
            db.commit()
            db.close()
            archive = gateway.Archive(path)
            self.assertEqual(archive.get_send("legacy-sent")["status"], "verified")
            self.assertEqual(archive.get_send("legacy-failed")["status"], "indeterminate")
            self.assertEqual(archive.get_send("fresh-pending")["status"], "pending")
            self.assertEqual(archive.get_send("stale-pending")["status"], "indeterminate")

    def test_failed_retryable_claim_is_atomic_across_archive_instances(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "archive.sqlite3"
            archive = gateway.Archive(path)
            key = "atomic-" + uuid.uuid4().hex
            archive.begin_send(key, "filehelper", "fixture")
            archive.update_send(key, "failed_retryable", 1, {"fixture": True})
            left = gateway.Archive(path)
            right = gateway.Archive(path)
            barrier = threading.Barrier(3)
            outcomes = []

            def claim(instance):
                barrier.wait()
                outcomes.append(instance.begin_send(key, "filehelper", "fixture")[1])

            threads = [threading.Thread(target=claim, args=(item,)) for item in (left, right)]
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(WAIT)
            self.assertEqual(sorted(outcomes), [False, True])
            self.assertEqual(archive.get_send(key)["attempt_count"], 2)

    def test_runtime_reaper_closes_abandoned_pending_send(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "archive.sqlite3"
            archive = gateway.Archive(path)
            key = "stale-runtime-" + uuid.uuid4().hex
            archive.begin_send(key, "filehelper", "fixture")
            db = sqlite3.connect(path)
            try:
                db.execute(
                    "UPDATE outbound_requests SET updated_at=? WHERE idempotency_key=?",
                    ("2000-01-01T00:00:00+00:00", key),
                )
                db.commit()
            finally:
                db.close()
            self.assertEqual(archive.expire_stale_pending(), 1)
            result = archive.get_send(key)
            self.assertEqual(result["status"], "indeterminate")
            self.assertEqual(result["detail"]["stage"], "stale_pending_recovery")

    def test_helpers(self):
        self.assertEqual(gateway.bounded_int("50", 10, 1, 100), 50)
        self.assertEqual(gateway.mask_identifier("wxid_123456789"), "wxi***789")
        with self.assertRaises(ValueError):
            gateway.bounded_int("101", 10, 1, 100)

    def test_no_profile_means_awaiting_scan(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        state._worker = lambda operation, payload=None, timeout=90: {
            "processRunning": True,
            "accounts": [],
        }
        state._refresh_connection_state()
        status = state.status()
        self.assertEqual(status["connection"], "awaiting_scan")
        self.assertFalse(status["qrAvailable"])
        self.assertEqual(status["qrLocation"], "native-weixin-window")

    def test_profile_means_connected(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        state._worker = lambda operation, payload=None, timeout=90: {
            "processRunning": True,
            "accounts": [{"wxid": "wxid_123456789"}],
        }
        state._refresh_connection_state()
        status = state.status()
        self.assertEqual(status["connection"], "connected")
        self.assertEqual(status["account"], "wxi***789")

    def test_cached_profile_keeps_background_reads_without_native_window(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        state._worker = lambda operation, payload=None, timeout=90: {
            "processRunning": True,
            "accounts": [],
            "cachedAccounts": [{"wxid": "wxid_123456789"}],
            "nativeSession": {"state": "window_unavailable"},
        }
        state._refresh_connection_state()
        status = state.status()
        self.assertEqual(status["connection"], "profile_cached")
        self.assertTrue(status["receiving"])
        self.assertFalse(status["nativeUiReady"])

    def test_capabilities_expose_read_only_cached_mode(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        state.phase = "profile_cached"
        capabilities = state.capabilities()
        self.assertTrue(capabilities["api"]["read"])
        self.assertFalse(capabilities["api"]["write"])
        self.assertTrue(capabilities["api"]["writeEndpoints"])
        self.assertTrue(capabilities["read"]["groups"])
        self.assertFalse(capabilities["write"]["text"])
        self.assertFalse(capabilities["write"]["files"])

    def test_read_only_key_is_accepted_for_reads_but_rejected_for_writes(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        state.phase = "profile_cached"
        state._worker = lambda operation, payload=None, timeout=90: []
        server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        server.app = state
        server.api_key = "f" * 40
        server.read_api_key = "r" * 40
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        try:
            read_request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/v1/capabilities",
                headers={"Authorization": "Bearer " + "r" * 40},
            )
            with urllib.request.urlopen(read_request, timeout=WAIT) as response:
                self.assertEqual(response.status, 200)
            write_request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/v1/messages/text",
                data=json.dumps({"receiver": "filehelper", "text": "fixture"}).encode(),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + "r" * 40,
                    "Idempotency-Key": "readonly-" + uuid.uuid4().hex,
                },
            )
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(write_request, timeout=WAIT)
            self.assertEqual(error.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()

    def test_send_is_idempotent_and_requires_verified_readback(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        # the UI writer is off by default (allowLegacyUiWrites=false);
        # the deployed config enables it
        state.allow_legacy_ui_writes = True
        state.phase = "connected"
        calls = []

        def fake_worker(operation, payload=None, timeout=90):
            calls.append((operation, payload, timeout))
            return {"verified": True, "resolvedTarget": "filehelper", **typed_sha(payload)}

        state._worker = fake_worker
        key = "test-" + uuid.uuid4().hex
        first = state.send_text("filehelper", "dry-run fixture", key,
                                 expected_sha256=text_sha("dry-run fixture"))
        second = state.send_text("filehelper", "dry-run fixture", key,
                                 expected_sha256=text_sha("dry-run fixture"))
        self.assertFalse(first["replayed"])
        self.assertEqual(first["status"], "verified")
        self.assertTrue(second["replayed"])
        self.assertEqual(second["status"], "verified")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "send_text")
        self.assertEqual(calls[0][1]["textSha256"], text_sha("dry-run fixture"))

    def test_text_is_canonicalized_before_hash_and_send(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        # the UI writer is off by default (allowLegacyUiWrites=false);
        # the deployed config enables it
        state.allow_legacy_ui_writes = True
        state.phase = "connected"
        seen = []
        state._worker = lambda operation, payload=None, timeout=90: (
            seen.append(payload["text"]) or {"verified": True, **typed_sha(payload)}
        )
        key = "canonical-" + uuid.uuid4().hex
        result = state.send_text("filehelper", "a\r\nb\n", key,
                                 expected_sha256=hashlib.sha256(b"a\nb").hexdigest())
        self.assertEqual(result["status"], "verified")
        self.assertEqual(seen, ["a\nb"])
        self.assertEqual(
            result["body_sha256"], hashlib.sha256(b"a\nb").hexdigest()
        )

    def test_send_refused_at_backend_gate_when_ui_writes_disabled(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211, "allowLegacyUiWrites": False})
        state.phase = "connected"
        self.assertFalse(state.allow_legacy_ui_writes)
        calls = []
        state._worker = lambda operation, payload=None, timeout=90: (
            calls.append(operation) or {"verified": True}
        )
        key = "backend-gate-" + uuid.uuid4().hex
        result = state.send_text("filehelper", "fixture", key, expected_sha256=text_sha("fixture"))
        self.assertEqual(result["status"], "failed_retryable")
        self.assertEqual(result["detail"]["bridge"]["stage"], "backend_gate")
        self.assertFalse(result["detail"]["bridge"]["dispatchAttempted"])
        self.assertEqual(calls, [])

    def test_text_hash_is_the_one_the_mcp_server_sends(self):
        # tests/test-mcp-behavior.mjs checks the MCP server against the same pair
        self.assertEqual(gateway.text_sha256("第一行\r\n第二行\r尾行\n\n"),
                         "8cb27d6de8a41cb01ed0819d2524041d205bd5ab9181abf01eadff964ede6dd3")

    def test_send_requires_matching_text_sha256_before_any_dispatch(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        # the UI writer is off by default (allowLegacyUiWrites=false);
        # the deployed config enables it
        state.allow_legacy_ui_writes = True
        state.phase = "connected"
        calls = []
        state._worker = lambda operation, payload=None, timeout=90: (
            calls.append(operation) or {"verified": True, **typed_sha(payload)}
        )
        for bad in (None, "", "abc", text_sha("other text"), "z" * 64):
            key = "sha-guard-" + uuid.uuid4().hex
            with self.assertRaises(ValueError) as raised:
                state.send_text("filehelper", "fixture", key, expected_sha256=bad)
            self.assertIn("X-Text-SHA256", str(raised.exception))
            # a refused request never claims the idempotency key
            with self.assertRaises(KeyError):
                state.archive.get_send(key)
        self.assertEqual(calls, [])
        # the hash is case-insensitive hex of the canonical text
        key = "sha-upper-" + uuid.uuid4().hex
        result = state.send_text("filehelper", "fixture\r\n", key,
                                 expected_sha256=text_sha("fixture").upper())
        self.assertEqual(result["status"], "verified")
        self.assertEqual(calls, ["send_text"])

    def test_predispatch_failure_retries_same_key(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        # the UI writer is off by default (allowLegacyUiWrites=false);
        # the deployed config enables it
        state.allow_legacy_ui_writes = True
        state.phase = "connected"
        calls = []

        def fake_worker(operation, payload=None, timeout=90):
            calls.append(operation)
            if len(calls) == 1:
                raise gateway.BridgeWorkerError(
                    "before dispatch", details={"dispatchAttempted": False}
                )
            return {"verified": True, **typed_sha(payload)}

        state._worker = fake_worker
        key = "retryable-" + uuid.uuid4().hex
        first = state.send_text("filehelper", "fixture", key, expected_sha256=text_sha("fixture"))
        second = state.send_text("filehelper", "fixture", key, expected_sha256=text_sha("fixture"))
        self.assertEqual(first["status"], "failed_retryable")
        self.assertEqual(second["status"], "verified")
        self.assertEqual(calls, ["send_text", "send_text"])

    def test_gateway_worker_lock_timeout_is_retryable(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        # the UI writer is off by default (allowLegacyUiWrites=false);
        # the deployed config enables it
        state.allow_legacy_ui_writes = True
        state.phase = "connected"

        class RefusingLock:
            def acquire(self, timeout=None):
                return False

            def locked(self):
                return False

        state.worker_lock = RefusingLock()
        key = "lock-timeout-" + uuid.uuid4().hex
        # Review fix (P6): writes are enabled here and _worker is the real one,
        # so never let a real bridge_worker send_text start if the lock order
        # ever changes.
        with mock.patch.object(gateway.subprocess, "run",
                               side_effect=AssertionError("real worker spawned")), \
                mock.patch.object(gateway.subprocess, "Popen",
                                  side_effect=AssertionError("real worker spawned")):
            result = state.send_text("filehelper", "fixture", key, expected_sha256=text_sha("fixture"))
        self.assertEqual(result["status"], "failed_retryable")
        self.assertEqual(result["detail"]["bridge"]["stage"], "gateway_lock")
        self.assertFalse(result["detail"]["bridge"]["dispatchAttempted"])

    def test_postdispatch_failure_is_not_retried(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        # the UI writer is off by default (allowLegacyUiWrites=false);
        # the deployed config enables it
        state.allow_legacy_ui_writes = True
        state.phase = "connected"
        calls = []
        state._worker = lambda operation, payload=None, timeout=90: (
            calls.append(operation) or {"verified": False, "dispatched": True, **typed_sha(payload)}
        )
        key = "indeterminate-" + uuid.uuid4().hex
        first = state.send_text("filehelper", "fixture", key, expected_sha256=text_sha("fixture"))
        second = state.send_text("filehelper", "fixture", key, expected_sha256=text_sha("fixture"))
        self.assertEqual(first["status"], "indeterminate")
        self.assertTrue(second["replayed"])
        self.assertEqual(calls, ["send_text"])

    def test_worker_hash_mismatch_is_indeterminate_not_verified(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        state.allow_legacy_ui_writes = True
        state.phase = "connected"
        calls = []
        state._worker = lambda operation, payload=None, timeout=90: (
            calls.append(operation) or {"verified": True, "textSha256": text_sha("other")}
        )
        key = "worker-hash-" + uuid.uuid4().hex
        first = state.send_text("filehelper", "fixture", key, expected_sha256=text_sha("fixture"))
        second = state.send_text("filehelper", "fixture", key, expected_sha256=text_sha("fixture"))
        self.assertEqual(first["status"], "indeterminate")
        self.assertEqual(first["detail"]["bridge"]["stage"], "worker_encoding_gate")
        self.assertTrue(first["detail"]["bridge"]["dispatchAttempted"])
        self.assertTrue(second["replayed"])
        self.assertEqual(calls, ["send_text"])

    def test_group_creation_requires_explicit_confirmation(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        state.phase = "connected"
        with self.assertRaises(ValueError):
            state.create_group(
                [{"username": "wxid_fixture", "query": "家人甲", "expectedName": "家人甲"}],
                "group-confirm-" + uuid.uuid4().hex,
                "PREVIEW",
            )

    def test_group_creation_is_idempotent_after_verified_readback(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        # the UI writer is off by default (allowLegacyUiWrites=false);
        # the deployed config enables it
        state.allow_legacy_ui_writes = True
        state.phase = "connected"
        calls = []

        def fake_worker(operation, payload=None, timeout=90):
            calls.append((operation, payload, timeout))
            return {
                "verified": True,
                "dispatched": True,
                "group": {"groupId": "fixture@chatroom", "name": "fixture"},
            }

        state._worker = fake_worker
        key = "group-idempotent-" + uuid.uuid4().hex
        members = [{"username": "wxid_fixture", "query": "家人甲", "expectedName": "家人甲"}]
        first = state.create_group(members, key, "EXECUTE")
        second = state.create_group(members, key, "EXECUTE")
        self.assertFalse(first["replayed"])
        self.assertTrue(second["replayed"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "create_group")

    def test_async_send_returns_pending_then_sent(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        # the UI writer is off by default (allowLegacyUiWrites=false);
        # the deployed config enables it
        state.allow_legacy_ui_writes = True
        state.phase = "connected"
        entered = threading.Event()
        release = threading.Event()

        def fake_worker(operation, payload=None, timeout=90):
            entered.set()
            release.wait(WAIT)
            return {"verified": True, **typed_sha(payload)}

        state._worker = fake_worker
        key = "async-" + uuid.uuid4().hex
        accepted = state.send_text("filehelper", "fixture", key, expected_sha256=text_sha("fixture"),
                                    respond_async=True)
        self.assertEqual(accepted["status"], "pending")
        self.assertTrue(entered.wait(WAIT))
        release.set()
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            current = state.outbound_status(key)
            if current["status"] != "pending":
                break
            time.sleep(0.02)
        self.assertEqual(current["status"], "verified")

    def test_async_accept_does_not_wait_for_connection_probe(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        # the UI writer is off by default (allowLegacyUiWrites=false);
        # the deployed config enables it
        state.allow_legacy_ui_writes = True
        state.phase = "starting"
        probe_entered = threading.Event()
        probe_release = threading.Event()
        probe_done = threading.Event()

        def slow_refresh():
            probe_entered.set()
            probe_release.wait(WAIT)
            probe_done.set()

        state._refresh_connection_state = slow_refresh
        worker_calls = []

        def refusing_worker(operation, payload=None, timeout=90):
            # Review fix (P6): the background _run_send must never reach the
            # real bridge worker from this test.
            worker_calls.append(operation)
            raise AssertionError("worker must not run")

        state._worker = refusing_worker
        key = "async-probe-" + uuid.uuid4().hex
        accepted = state.send_text("filehelper", "fixture", key, expected_sha256=text_sha("fixture"),
                                    respond_async=True)
        self.assertEqual(accepted["status"], "pending")
        self.assertTrue(probe_entered.wait(WAIT))
        self.assertFalse(probe_done.is_set())  # accepted while the probe was still running
        probe_release.set()
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            if state.outbound_status(key)["status"] != "pending":
                break
            time.sleep(0.02)
        self.assertEqual(worker_calls, [])

    def test_async_http_returns_202_and_status_endpoint_verifies(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        # the UI writer is off by default (allowLegacyUiWrites=false);
        # the deployed config enables it
        state.allow_legacy_ui_writes = True
        state.phase = "connected"
        entered = threading.Event()
        release = threading.Event()

        def fake_worker(operation, payload=None, timeout=90):
            entered.set()
            release.wait(WAIT)
            return {"verified": True, "timings": {"fixtureMs": 1}, **typed_sha(payload)}

        state._worker = fake_worker
        # fix 2026-10-28: an unknown logged-in account freezes every write (423)
        state.account = OWNER_WXID
        server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        server.app = state
        server.api_key = "k" * 40
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        key = "async-http-" + uuid.uuid4().hex
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/v1/messages/text",
            data=json.dumps({"receiver": "filehelper", "text": "fixture"}).encode(),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-API-Key": "k" * 40,
                "Idempotency-Key": key,
                "Prefer": "respond-async",
                "X-Text-SHA256": text_sha("fixture"),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=WAIT) as response:
                accepted = json.load(response)
                self.assertEqual(response.status, 202)
                self.assertEqual(response.headers["Preference-Applied"], "respond-async")
                location = response.headers["Location"]
            self.assertEqual(accepted["status"], "pending")
            self.assertTrue(entered.wait(WAIT))
            release.set()
            deadline = time.monotonic() + WAIT
            while time.monotonic() < deadline:
                status_request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}{location}",
                    headers={"X-API-Key": "k" * 40},
                )
                with urllib.request.urlopen(status_request, timeout=WAIT) as response:
                    current = json.load(response)
                if current["status"] != "pending":
                    break
                time.sleep(0.02)
            self.assertEqual(current["status"], "verified")
        finally:
            release.set()
            server.shutdown()
            server.server_close()

    def test_monitor_probes_even_while_worker_is_busy(self):
        """GW1 fix 2026-10-28: the login probe is lock-free and never skipped."""
        state = gateway.GatewayState({
            "bind": "127.0.0.1", "port": 3211, "monitorIntervalSeconds": 15,
        })
        refreshed = []
        state._ensure_weixin_running = lambda: None
        state._refresh_connection_state = lambda: refreshed.append(True)

        class OneLoop:
            def is_set(self):
                return False

            def wait(self, timeout):
                return True

        state.stop_event = OneLoop()
        state.worker_lock.acquire()
        try:
            state._monitor_loop()
        finally:
            state.worker_lock.release()
        self.assertEqual(refreshed, [True])

    def test_probe_runs_without_the_worker_lock_and_stamps_time(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        state.worker_lock.acquire()
        try:
            with mock.patch.object(gateway.subprocess, "run") as run:
                run.return_value = types.SimpleNamespace(
                    stdout=gateway.RESULT_PREFIX + json.dumps({"ok": True, "data": {
                        "processRunning": True, "accounts": [{"wxid": "wxid_owner0000001"}],
                        "cachedAccounts": [], "nativeSession": {"state": "chat_ui"}}}),
                    stderr="", returncode=0)
                state._refresh_connection_state()
        finally:
            state.worker_lock.release()
        self.assertEqual((state.phase, state.account, state.last_probe_ok),
                         ("connected", "wxid_owner0000001", True))
        self.assertIsNotNone(state.last_probe_at)


class BridgeWorkerTests(unittest.TestCase):
    def _background_send_fixture(self, mode, target=None, events=None,
                                 input_name="Fixture Name", initial_value=""):
        events = [] if events is None else events
        class ValueReader:
            Value = initial_value

        reader = ValueReader()

        class Writer:
            def SetValue(self, value):
                events.append(("set", value))
                reader.Value = value

        def dispatch_effect():
            # The single dispatch action (personal: Invoke on the bound Send
            # button, or the Enter fallback; group: posted Enter).
            if mode == "consume":
                reader.Value = ""
            elif mode == "raise":
                raise RuntimeError("fixture dispatch failure")

        class Window:
            NativeWindowHandle = 123

        window = Window()

        # 2026-10: the personal path binds the Send button inside the same
        # mmui::ChatInputView container and native window as the input
        # (_personal_send_control); the virtual controls carry no HWND of
        # their own and resolve it through their parents.
        class Virtual:
            NativeWindowHandle = 0
            ControlTypeName = "PaneControl"
            ClassName = ""
            Name = ""

            def __init__(self, runtime_id, parent):
                self._runtime_id = runtime_id
                self._parent = parent

            def GetRuntimeId(self):
                return list(self._runtime_id)

            def GetParentControl(self):
                return self._parent

            def GetChildren(self):
                return []

        class Invoker:
            def Invoke(self):
                events.append(("invoke",))
                dispatch_effect()

        class SendButton(Virtual):
            ControlTypeName = "ButtonControl"
            Name = "发送"
            IsEnabled = True

            def GetInvokePattern(self):
                return Invoker()

        class Container(Virtual):
            ClassName = "mmui::ChatInputView"

            def GetChildren(self):
                return [input_control, send_button]

        container = Container((42, 2), window)
        send_button = SendButton((42, 3), container)

        class Input(Virtual):
            Name = input_name
            ControlTypeName = "EditControl"
            ClassName = "mmui::ChatInputField"

            def GetLegacyIAccessiblePattern(self):
                return Writer()

            def GetValuePattern(self):
                return reader

        input_control = Input((42, 1), container)

        class Driver:
            _win = None

            def _find_main(self):
                return window

            def _chat_input(self, window):
                return input_control

        win32gui = types.ModuleType("win32gui")
        win32gui.GetForegroundWindow = lambda: 77
        uia_driver = types.ModuleType("wechatauto.uia_driver")
        uia_driver.WeChatUIA = lambda timeout=5: Driver()
        def post_enter(hwnd):
            events.append(("enter", hwnd))
            dispatch_effect()
        patches = [
            mock.patch.dict(sys.modules, {
                "win32gui": win32gui,
                "wechatauto.uia_driver": uia_driver,
            }),
            mock.patch.object(bridge, "detect_native_session", return_value={"state": "chat_ui"}),
            mock.patch.object(bridge, "_open_chat_window_message", return_value=False),
            mock.patch.object(bridge, "_post_enter", side_effect=post_enter),
            mock.patch.object(
                bridge, "_post_window_click",
                side_effect=lambda hwnd, control: events.append(
                    ("click", hwnd, control is input_control)),
            ),
            mock.patch.object(bridge, "_restore_foreground", return_value=True),
            mock.patch.object(bridge.time, "sleep", return_value=None),
        ]
        if mode == "timeout":
            # one expired 3 s wait per dispatch action (personal: Invoke, then
            # the single Enter fallback; group: Enter only)
            patches.append(mock.patch.object(bridge.time, "time",
                                             side_effect=[100.0, 104.0, 200.0, 204.0]))
        with ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            return bridge.background_send_text(
                target or {"query": "Fixture Name", "expectedName": "Fixture Name"}, "fixture"
            )

    def test_background_send_marks_dispatch_boundary_and_consumption(self):
        consumed = self._background_send_fixture("consume")
        self.assertTrue(consumed["dispatched"])
        self.assertEqual(consumed["timings"]["dispatchMethod"], "invoke")
        raised_events = []
        with self.assertRaises(bridge.SendOperationError) as raised:
            self._background_send_fixture("raise", events=raised_events)
        self.assertTrue(raised.exception.dispatch_attempted)
        self.assertEqual(raised.exception.stage, "dispatch")
        # exactly one action: never fall back to Enter after an Invoke error,
        # and never clear text that may already be in flight
        self.assertEqual(raised_events, [("set", "fixture"), ("invoke",)])
        timeout_events = []
        with self.assertRaises(bridge.SendOperationError) as timed_out:
            self._background_send_fixture("timeout", events=timeout_events)
        self.assertTrue(timed_out.exception.dispatch_attempted)
        self.assertEqual(timed_out.exception.stage, "dispatch")
        self.assertEqual(timeout_events, [("set", "fixture"), ("invoke",),
                                          ("click", 123, True), ("enter", 123)])

    def test_background_send_refuses_existing_personal_draft(self):
        events = []
        with self.assertRaises(bridge.SendOperationError) as raised:
            self._background_send_fixture("consume", events=events,
                                          initial_value="user draft")
        self.assertFalse(raised.exception.dispatch_attempted)
        self.assertEqual(raised.exception.stage, "existing_draft_guard")
        self.assertEqual(events, [])

    def test_group_send_focuses_input_through_main_window_before_dispatch(self):
        events = []
        group = {
            "query": "123@chatroom", "expectedName": "Fixture、Name",
            "isGroup": True, "memberNames": ["Fixture", "Name"], "alwaysSearch": True,
        }
        consumed = self._background_send_fixture(
            "consume", target=group, events=events, input_name="Fixture、Name")
        self.assertTrue(consumed["dispatched"])
        self.assertFalse(consumed["usesHostCursor"])
        self.assertEqual(
            events,
            [("click", 123, True), ("set", "fixture"), ("enter", 123)],
        )
        personal_events = []
        self._background_send_fixture("consume", events=personal_events)
        self.assertNotIn("click", [event[0] for event in personal_events])
        self.assertEqual(personal_events, [("set", "fixture"), ("invoke",)])

    def _session_list_fixture(self, names, offset, hidden=False, current="Somebody Else"):
        """A virtualized session list: viewport of 5 cells plus recycled neighbours."""
        class Rect:
            def __init__(self, left, top, right, bottom):
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        state = {"offset": offset, "hidden": hidden, "clicked": [], "wheel": [],
                 "chat": current}
        cell_height = 130

        class Cell:
            ClassName = "mmui::ChatSessionCell"

            def __init__(self, index):
                self.index = index
                self.Name = names[index] + "\n12:00"
                self.AutomationId = "session_item_" + names[index]
                top = 160 + (index - state["offset"]) * cell_height
                self.BoundingRectangle = Rect(134, top, 854, top + cell_height)

        class SessionList:
            BoundingRectangle = Rect(134, 160, 854, 880)

            def Exists(self, *args):
                return not state["hidden"]

            def GetChildren(self):
                first = max(0, state["offset"] - 1)
                last = min(len(names), state["offset"] + 7)
                return [Cell(index) for index in range(first, last)]

        class Tab:
            ClassName = "mmui::XTabBarItem"
            Name = "微信"

            def Exists(self, *args):
                return True

        class Window:
            NativeWindowHandle = 555

            def ListControl(self, **kwargs):
                assert kwargs == {"AutomationId": "session_list"}
                return SessionList()

            def ButtonControl(self, **kwargs):
                return Tab()

        class Input:
            @property
            def Name(self):
                return state["chat"]

        class Driver:
            def _chat_input(self, window):
                return Input()

        def click(control):
            if isinstance(control, Tab):
                state["clicked"].append("tab")
                state["hidden"] = False
            else:
                state["clicked"].append(control.AutomationId)
                state["chat"] = names[control.index]

        def wheel(hwnd, x, y, direction):
            state["wheel"].append((hwnd, x, y, direction))
            state["offset"] = min(max(0, state["offset"] + direction), len(names) - 5)

        patches = [
            mock.patch.object(bridge, "_post_control_click", side_effect=click),
            mock.patch.object(bridge, "_post_wheel", side_effect=wheel),
            mock.patch.object(bridge, "_walk_controls", side_effect=AssertionError("depth walk")),
            mock.patch.object(bridge.time, "sleep", return_value=None),
        ]
        return Driver(), Window(), state, patches

    def _open_group(self, names, offset, members, hidden=False, current="Somebody Else"):
        driver, window, state, patches = self._session_list_fixture(
            names, offset, hidden, current)
        target = {
            "query": "123@chatroom", "expectedName": "、".join(members),
            "isGroup": True, "memberNames": members, "alwaysSearch": True,
        }
        with ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            try:
                return bridge._open_chat_window_message(driver, window, target), state
            except Exception as exc:
                exc.state = state
                raise

    def test_group_navigation_scrolls_virtualized_session_list(self):
        names = ["Chat %02d" % index for index in range(30)]
        names[18] = "Alice、Bob、Carol"
        opened, state = self._open_group(names, 6, ["Alice", "Bob", "Carol"])
        self.assertTrue(opened)
        self.assertEqual(state["clicked"], ["session_item_Alice、Bob、Carol"])
        self.assertEqual(state["chat"], "Alice、Bob、Carol")
        # Toward the newest sessions until the top stops moving, then down.
        directions = [item[3] for item in state["wheel"]]
        first_down = directions.index(1)
        self.assertGreaterEqual(first_down, 6)
        self.assertEqual(set(directions[:first_down]), {-1})
        self.assertEqual(set(directions[first_down:]), {1})
        # Wheel messages target the main window at the list centre.
        self.assertTrue(all(item[:3] == (555, 494, 520) for item in state["wheel"]))

    def test_group_navigation_uses_visible_cell_without_scrolling(self):
        names = ["Chat %02d" % index for index in range(10)]
        names[2] = "Alice、Bob"
        opened, state = self._open_group(names, 0, ["Alice", "Bob"])
        self.assertTrue(opened)
        self.assertEqual(state["wheel"], [])
        self.assertEqual(state["clicked"], ["session_item_Alice、Bob"])

    def test_group_navigation_reveals_list_hidden_by_narrow_window(self):
        names = ["Chat %02d" % index for index in range(10)]
        names[1] = "Alice、Bob"
        opened, state = self._open_group(names, 0, ["Alice", "Bob"], hidden=True)
        self.assertTrue(opened)
        self.assertEqual(state["clicked"], ["tab", "session_item_Alice、Bob"])

    def test_group_navigation_rejects_ambiguous_cells(self):
        # Two visible cells with the same exact title (two unnamed groups with
        # the same members) are ambiguous; neither is clicked.
        names = ["Chat %02d" % index for index in range(10)]
        names[1] = "Alice、Bob"
        names[3] = "Bob、Alice"
        with self.assertRaises(ValueError) as raised:
            self._open_group(names, 0, ["Alice", "Bob"])
        self.assertEqual(raised.exception.state["clicked"], [])

    # C-01: exact unnamed-group identity -------------------------------------

    def test_group_title_helpers_are_exact(self):
        self.assertEqual(bridge._split_group_title(" 甲 、乙、 丙\n12:00"), {"甲", "乙", "丙"})
        self.assertEqual(bridge._split_group_title(""), {""})
        matches = bridge._group_title_matches
        self.assertTrue(matches("甲、乙", ["甲", "乙"]))
        self.assertTrue(matches("乙 、 甲\n[图片]\n15:50", ["甲", "乙"]))
        self.assertFalse(matches("甲、乙、丙", ["甲", "乙"]))      # superset
        self.assertFalse(matches("甲、乙", ["甲", "乙", "丙"]))      # subset
        self.assertFalse(matches("李明、张三", ["明", "张三"]))      # substring overlap
        self.assertFalse(matches("甲、乙", ["甲", "甲", "乙"]))      # duplicate name
        self.assertFalse(matches("甲", ["甲"]))                    # two-person group
        self.assertFalse(matches("甲、乙、丙、丁…", ["甲", "乙", "丙", "丁", "戊"]))
        self.assertFalse(matches("甲、、乙", ["甲", "乙"]))

    def test_group_send_refuses_superset_title_before_dispatch(self):
        # G7: navigation was (wrongly) skipped while 甲、乙、丙 is open; the
        # pre-dispatch check must refuse a target of 甲、乙.
        events = []
        group = {
            "query": "123@chatroom", "expectedName": "甲、乙",
            "isGroup": True, "memberNames": ["甲", "乙"], "alwaysSearch": True,
        }
        with self.assertRaises(bridge.SendOperationError) as raised:
            self._background_send_fixture(
                "consume", target=group, events=events, input_name="甲、乙、丙")
        self.assertFalse(raised.exception.dispatch_attempted)
        self.assertEqual(raised.exception.stage, "target_verify")
        self.assertIn("group identity not exact", str(raised.exception))
        self.assertNotIn("enter", [event[0] for event in events])
        self.assertNotIn("click", [event[0] for event in events])

    def test_group_navigation_does_not_skip_on_open_superset(self):
        names = ["Chat %02d" % index for index in range(10)]
        names[1] = "甲、乙、丙"
        names[4] = "乙、甲"
        opened, state = self._open_group(names, 0, ["甲", "乙"], current="甲、乙、丙")
        self.assertTrue(opened)
        self.assertEqual(state["clicked"], ["session_item_乙、甲"])
        self.assertEqual(state["chat"], "乙、甲")

    def test_group_navigation_never_clicks_superset_only_cell(self):
        # G6: only the superset group is in the list.
        names = ["Chat %02d" % index for index in range(10)]
        names[2] = "甲、乙、丙"
        with self.assertRaises(RuntimeError) as raised:
            self._open_group(names, 0, ["甲", "乙"])
        self.assertIn("not present in the current session list", str(raised.exception))
        self.assertEqual(raised.exception.state["clicked"], [])

    def test_two_person_group_is_refused_before_any_ui_action(self):
        # G7b: [me, 甲] has the title 甲, the same as the personal chat 甲.
        group = {
            "query": "123@chatroom", "expectedName": "甲",
            "isGroup": True, "memberNames": ["甲"], "alwaysSearch": True,
        }
        events = []
        with mock.patch.object(bridge, "detect_native_session",
                               side_effect=AssertionError("UI touched")):
            with self.assertRaises(bridge.SendOperationError) as raised:
                bridge.background_send_text(group, "fixture")
        self.assertFalse(raised.exception.dispatch_attempted)
        self.assertEqual(raised.exception.stage, "target_identity")
        self.assertIn("two-person group identity ambiguous", str(raised.exception))
        # The navigation entry point refuses on its own as well, with the
        # personal chat 甲 open and in the list.
        names = ["Chat %02d" % index for index in range(10)]
        names[0] = "甲"
        with self.assertRaises(bridge.SendOperationError) as nav:
            self._open_group(names, 0, ["甲"], current="甲")
        self.assertFalse(nav.exception.dispatch_attempted)
        self.assertEqual(nav.exception.state["clicked"], [])
        # Two members with the same display name are just as ambiguous.
        group["memberNames"] = ["甲", "甲"]
        with self.assertRaises(bridge.SendOperationError) as same:
            self._background_send_fixture(
                "consume", target=group, events=events, input_name="甲、甲")
        self.assertFalse(same.exception.dispatch_attempted)
        self.assertEqual(events, [])

    def test_exact_unordered_group_title_is_accepted(self):
        names = ["Chat %02d" % index for index in range(10)]
        names[3] = "丙 、甲、 乙"
        opened, state = self._open_group(names, 0, ["甲", "乙", "丙"])
        self.assertTrue(opened)
        self.assertEqual(state["clicked"], ["session_item_丙 、甲、 乙"])
        # Already open under Weixin's own member order: no navigation.
        opened, state = self._open_group(names, 0, ["甲", "乙", "丙"], current="乙、丙、甲")
        self.assertFalse(opened)
        self.assertEqual(state["clicked"], [])
        events = []
        group = {
            "query": "123@chatroom", "expectedName": "丙、乙、甲",
            "isGroup": True, "memberNames": ["丙", "乙", "甲"], "alwaysSearch": True,
        }
        consumed = self._background_send_fixture(
            "consume", target=group, events=events, input_name="乙、甲、丙")
        self.assertTrue(consumed["dispatched"])
        self.assertEqual(events, [("click", 123, True), ("set", "fixture"), ("enter", 123)])

    def test_truncated_group_title_is_refused(self):
        members = ["甲", "乙", "丙", "丁", "戊", "己"]
        names = ["Chat %02d" % index for index in range(10)]
        names[2] = "甲、乙、丙、丁…"
        with self.assertRaises(RuntimeError) as raised:
            self._open_group(names, 0, members)
        self.assertEqual(raised.exception.state["clicked"], [])
        events = []
        group = {
            "query": "123@chatroom", "expectedName": "、".join(members),
            "isGroup": True, "memberNames": members, "alwaysSearch": True,
        }
        with self.assertRaises(bridge.SendOperationError) as verify:
            self._background_send_fixture(
                "consume", target=group, events=events, input_name="甲、乙、丙、丁...")
        self.assertFalse(verify.exception.dispatch_attempted)
        self.assertNotIn("enter", [event[0] for event in events])

    def test_member_name_with_separator_is_refused(self):
        group = {
            "query": "123@chatroom", "expectedName": "甲、乙、丙",
            "isGroup": True, "memberNames": ["甲、乙", "丙"], "alwaysSearch": True,
        }
        with mock.patch.object(bridge, "detect_native_session",
                               side_effect=AssertionError("UI touched")):
            with self.assertRaises(bridge.SendOperationError) as raised:
                bridge.background_send_text(group, "fixture")
        self.assertFalse(raised.exception.dispatch_attempted)
        self.assertIn("group identity not exact", str(raised.exception))

    def _group_profile(self, directory, rooms, contacts):
        """contact.db with chat_room/chatroom_member; rooms: {room: [member usernames]}."""
        path = pathlib.Path(directory) / "contact.db"
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT, alias TEXT, "
            "nick_name TEXT, remark TEXT)"
        )
        conn.execute("CREATE TABLE chat_room(id INTEGER PRIMARY KEY, username TEXT, owner TEXT)")
        conn.execute("CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER)")
        ids = {}
        for username, nick_name in contacts:
            cursor = conn.execute(
                "INSERT INTO contact(username, alias, nick_name, remark) VALUES(?,?,?,?)",
                (username, "", nick_name, ""),
            )
            ids[username] = cursor.lastrowid
        for room, members in rooms.items():
            room_id = conn.execute(
                "INSERT INTO chat_room(username, owner) VALUES(?, '')", (room,)
            ).lastrowid
            for member in members:
                conn.execute(
                    "INSERT INTO chatroom_member VALUES(?, ?)", (room_id, ids[member])
                )
        conn.commit()
        conn.close()

        class FakeDB:
            unkeyed = []
            _db_files = [("contact/contact.db", str(path), None)]

            def get_self_info(self):
                return {"username": "wxid_me"}

            def _open(self, rel):
                result = sqlite3.connect(path)
                result.row_factory = sqlite3.Row
                return result

        return FakeDB()

    def test_group_resolve_flags_identity_collisions(self):
        contacts = [("wxid_me", "Me"), ("wxid_a", "甲"), ("wxid_b", "乙"),
                    ("wxid_c", "丙")]
        with tempfile.TemporaryDirectory() as directory:
            db = self._group_profile(directory, {
                "1@chatroom": ["wxid_me", "wxid_a", "wxid_b"],
                "2@chatroom": ["wxid_me", "wxid_a", "wxid_b", "wxid_c"],
            }, contacts)
            target = bridge.resolve_send_target(db, "1@chatroom")
            self.assertEqual(target["memberNames"], ["乙", "甲"])
            self.assertIsNone(target["identityConflict"])
            self.assertEqual(bridge._group_identity_names(target), ["乙", "甲"])
        with tempfile.TemporaryDirectory() as directory:
            db = self._group_profile(directory, {
                "1@chatroom": ["wxid_me", "wxid_a", "wxid_b"],
                "3@chatroom": ["wxid_a", "wxid_b"],
            }, contacts)
            target = bridge.resolve_send_target(db, "1@chatroom")
            self.assertEqual(target["identityConflict"],
                             "another group has the same member names")
            with self.assertRaises(bridge.SendOperationError) as raised:
                bridge._group_identity_names(target)
            self.assertFalse(raised.exception.dispatch_attempted)
        with tempfile.TemporaryDirectory() as directory:
            db = self._group_profile(directory, {
                "1@chatroom": ["wxid_me", "wxid_a", "wxid_b"],
            }, contacts + [("wxid_d", "甲 、乙")])
            target = bridge.resolve_send_target(db, "1@chatroom")
            self.assertEqual(target["identityConflict"],
                             "another chat is titled with the same member names")

    def test_group_navigation_reports_missing_group_after_bounded_scroll(self):
        names = ["Chat %02d" % index for index in range(12)]
        with self.assertRaises(RuntimeError) as raised:
            self._open_group(names, 2, ["Alice", "Bob"])
        self.assertIn("not present in the current session list", str(raised.exception))
        state = raised.exception.state
        self.assertEqual(state["clicked"], [])
        self.assertLess(len(state["wheel"]), 2 * bridge.GROUP_SESSION_SCROLL_STEPS)

    def _open_target(self, names, offset, target, current="Somebody Else"):
        driver, window, state, patches = self._session_list_fixture(names, offset, False, current)
        with ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            try:
                return bridge._open_chat_window_message(driver, window, target), state
            except Exception as exc:
                exc.state = state
                raise

    def test_group_navigation_reaches_group_far_down_a_long_list(self):
        # 2026-10-19: an unnamed group 61 notches below a list that started
        # mid-way was missed by the old 40-step limit.
        names = ["Chat %03d" % index for index in range(400)]
        names[300] = "Alex、Blake、Casey"
        opened, state = self._open_group(names, 20, ["Alex", "Blake", "Casey"])
        self.assertTrue(opened)
        self.assertEqual(state["clicked"], ["session_item_Alex、Blake、Casey"])
        # Several notches per step, still never jumping over the viewport.
        self.assertLess(len(state["wheel"]), 2 * 300)

    def test_group_navigation_stops_when_time_budget_is_spent(self):
        names = ["Chat %03d" % index for index in range(400)]
        clock = {"now": 1000.0}

        def monotonic():
            clock["now"] += 5.0
            return clock["now"]

        with mock.patch.object(bridge.time, "monotonic", side_effect=monotonic):
            with self.assertRaises(RuntimeError) as raised:
                self._open_group(names, 0, ["Alice", "Bob"])
        self.assertIn("not present in the current session list", str(raised.exception))
        steps = bridge.GROUP_SESSION_SCROLL_BUDGET_S / 5.0
        self.assertLessEqual(len(raised.exception.state["wheel"]),
                             (steps + 1) * bridge.GROUP_SESSION_WHEEL_NOTCHES)

    @staticmethod
    def _named_group(title="示例公司"):
        return {
            "query": "9@chatroom", "expectedName": title, "isGroup": True,
            "groupTitle": title, "memberNames": ["甲", "乙"], "alwaysSearch": True,
            "identityConflict": None,
        }

    def test_named_group_opens_by_exact_title(self):
        names = ["Chat %02d" % index for index in range(60)]
        names[40] = "示例公司"
        opened, state = self._open_target(names, 0, self._named_group())
        self.assertTrue(opened)
        self.assertEqual(state["clicked"], ["session_item_示例公司"])
        self.assertEqual(state["chat"], "示例公司")

    def test_named_group_title_must_match_exactly(self):
        names = ["Chat %02d" % index for index in range(20)]
        names[3] = "示例公司 测试"
        names[5] = "示例公司群"
        names[7] = "甲、乙"   # the members' title is not this named group
        with self.assertRaises(RuntimeError) as raised:
            self._open_target(names, 0, self._named_group())
        self.assertIn("not present in the current session list", str(raised.exception))
        self.assertEqual(raised.exception.state["clicked"], [])

    def test_named_group_with_two_matching_cells_is_refused(self):
        names = ["Chat %02d" % index for index in range(10)]
        names[1] = "示例公司"
        names[3] = "示例公司"
        with self.assertRaises(ValueError):
            self._open_target(names, 0, self._named_group())

    def test_named_group_already_open_needs_no_navigation(self):
        names = ["Chat %02d" % index for index in range(10)]
        opened, state = self._open_target(names, 0, self._named_group(), current="示例公司")
        self.assertFalse(opened)
        self.assertEqual(state["wheel"], [])
        self.assertEqual(state["clicked"], [])

    def test_named_group_pre_dispatch_check_uses_title(self):
        events = []
        sent = self._background_send_fixture(
            "consume", target=self._named_group(), events=events, input_name="示例公司")
        self.assertTrue(sent["dispatched"])
        events = []
        with self.assertRaises(bridge.SendOperationError) as raised:
            self._background_send_fixture(
                "consume", target=self._named_group(), events=events, input_name="示例公司群")
        self.assertFalse(raised.exception.dispatch_attempted)
        self.assertEqual(raised.exception.stage, "target_verify")
        self.assertNotIn("enter", [event[0] for event in events])

    # 2026-10-23: Weixin 4.1.15 appends its voice-input hint to the input Name.
    VOICE_HINT = "按住鼠标 语音输入文字"

    def test_chat_input_title_strips_only_the_exact_voice_hint(self):
        self.assertEqual(bridge._chat_input_title("示例学习群" + self.VOICE_HINT), "示例学习群")
        self.assertEqual(bridge._chat_input_title("示例学习群"), "示例学习群")
        self.assertEqual(bridge._chat_input_title("示例学习群按住鼠标"), "示例学习群按住鼠标")
        self.assertEqual(bridge._chat_input_title(self.VOICE_HINT), self.VOICE_HINT)
        self.assertEqual(bridge._chat_input_title(None), "")

    def test_named_group_opens_when_input_name_carries_voice_hint(self):
        names = ["Chat %02d" % index for index in range(10)]
        names[4] = "示例公司"
        driver, window, state, patches = self._session_list_fixture(names, 0)

        def click(control):
            state["clicked"].append(control.AutomationId)
            state["chat"] = names[control.index] + self.VOICE_HINT

        patches[0] = mock.patch.object(bridge, "_post_control_click", side_effect=click)
        with ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            opened = bridge._open_chat_window_message(driver, window, self._named_group())
        self.assertTrue(opened)
        self.assertEqual(state["clicked"], ["session_item_示例公司"])

    def test_named_group_with_voice_hint_already_open_needs_no_navigation(self):
        names = ["Chat %02d" % index for index in range(10)]
        opened, state = self._open_target(
            names, 0, self._named_group(), current="示例公司" + self.VOICE_HINT)
        self.assertFalse(opened)
        self.assertEqual(state["clicked"], [])

    def test_pre_dispatch_check_ignores_voice_hint_but_stays_exact(self):
        sent = self._background_send_fixture(
            "consume", target=self._named_group(), input_name="示例公司" + self.VOICE_HINT)
        self.assertTrue(sent["dispatched"])
        events = []
        with self.assertRaises(bridge.SendOperationError) as raised:
            self._background_send_fixture(
                "consume", target=self._named_group(), events=events,
                input_name="示例公司群" + self.VOICE_HINT)
        self.assertEqual(raised.exception.stage, "target_verify")
        self.assertNotIn("enter", [event[0] for event in events])
        group = {
            "query": "123@chatroom", "expectedName": "Fixture、Name",
            "isGroup": True, "memberNames": ["Fixture", "Name"], "alwaysSearch": True,
        }
        sent = self._background_send_fixture(
            "consume", target=group, input_name="Fixture、Name" + self.VOICE_HINT)
        self.assertTrue(sent["dispatched"])

    def test_named_group_empty_or_conflicting_title_is_refused_before_ui(self):
        empty = self._named_group("")
        with self.assertRaises(bridge.SendOperationError) as raised:
            bridge._group_identity_names(empty)
        self.assertFalse(raised.exception.dispatch_attempted)
        conflict = self._named_group()
        conflict["identityConflict"] = "another chat has the same title"
        with self.assertRaises(bridge.SendOperationError):
            bridge._group_identity_names(conflict)

    def test_group_resolve_uses_group_title_and_flags_same_title(self):
        contacts = [("wxid_me", "Me"), ("wxid_a", "甲"), ("wxid_b", "乙"),
                    ("9@chatroom", "示例公司")]
        rooms = {"9@chatroom": ["wxid_me", "wxid_a", "wxid_b"]}
        with tempfile.TemporaryDirectory() as directory:
            db = self._group_profile(directory, rooms, contacts)
            target = bridge.resolve_send_target(db, "9@chatroom")
            self.assertEqual(target["groupTitle"], "示例公司")
            self.assertEqual(target["expectedName"], "示例公司")
            self.assertIsNone(target["identityConflict"])
            self.assertEqual(bridge._group_identity_names(target), [])
        with tempfile.TemporaryDirectory() as directory:
            db = self._group_profile(directory, rooms, contacts + [("wxid_x", "示例公司")])
            target = bridge.resolve_send_target(db, "9@chatroom")
            self.assertEqual(target["identityConflict"], "another chat has the same title")

    def test_group_resolve_keeps_unnamed_group_on_member_names(self):
        contacts = [("wxid_me", "Me"), ("wxid_a", "甲"), ("wxid_b", "乙"),
                    ("8@chatroom", "")]
        with tempfile.TemporaryDirectory() as directory:
            db = self._group_profile(directory, {"8@chatroom": ["wxid_me", "wxid_a", "wxid_b"]},
                                     contacts)
            target = bridge.resolve_send_target(db, "8@chatroom")
            self.assertNotIn("groupTitle", target)
            self.assertEqual(target["memberNames"], ["乙", "甲"])

    def test_cross_process_lock_serializes_cache_access(self):
        code = (
            "import importlib.util,sys;"
            "s=importlib.util.spec_from_file_location('child_bridge',sys.argv[1]);"
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
            "\nwith m.exclusive_bridge_lock(timeout=2):"
            "\n print('LOCKED',flush=True);sys.stdin.read()"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(BRIDGE_TARGET)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=os.environ.copy(),
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), "LOCKED")
            with self.assertRaises(TimeoutError):
                with bridge.exclusive_bridge_lock(timeout=0.1):
                    pass
        finally:
            _, stderr = child.communicate(timeout=WAIT)
        self.assertEqual(child.returncode, 0, stderr)

    def test_zstd_and_line_endings(self):
        import zstandard

        original = "第一行\r\n第二行\n"
        blob = zstandard.ZstdCompressor().compress(original.encode("utf-8"))
        decoded = bridge.decode_message_content(blob)
        self.assertEqual(bridge.canonical_text(decoded), "第一行\n第二行")

    def test_zstd_output_is_bounded(self):
        import zstandard

        blob = zstandard.ZstdCompressor().compress(b"x" * (bridge.MAX_DECOMPRESSED_TEXT + 1))
        self.assertEqual(bridge.decode_message_content(blob), "[文本]")

    def test_chat_list_skips_message_shards_unless_counts_requested(self):
        class FakeDB:
            def get_sessions(self, limit):
                return [{"username": "wxid_fixture", "last_timestamp": 1}]

            def get_nickname(self, user):
                return "Fixture Name"

            def _message_dbs(self):
                raise AssertionError("message shards must not be scanned by default")

        rows = bridge.chats(FakeDB(), 5, include_counts=False)
        self.assertEqual(rows[0]["chatId"], "wxid_fixture")
        self.assertIsNone(rows[0]["messageCount"])
        self.assertFalse(rows[0]["messageCountComputed"])

    def test_media_metadata_is_bounded_and_extracts_hash_without_blob(self):
        class Row(dict):
            pass

        row = Row(
            local_id=7,
            local_type=49,
            message_content=b'<file filename="report.pdf" md5="0123456789abcdef0123456789abcdef">',
            packed_info_data=None,
            source=None,
        )
        metadata = bridge._media_metadata(row, {"type": "文件/链接/卡片"})
        self.assertEqual(metadata["localId"], 7)
        self.assertEqual(metadata["md5"], "0123456789abcdef0123456789abcdef")
        self.assertEqual(metadata["filename"], "report.pdf")
        self.assertNotIn("message_content", metadata)

    def test_baseline_and_incremental_readback_use_exact_table(self):
        receiver = "wxid_fixture"
        table = bridge._message_table_name(receiver)
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "message.db"
            conn = sqlite3.connect(path)
            conn.execute(
                f'CREATE TABLE "{table}" ('
                "local_id INTEGER, server_id INTEGER, local_type INTEGER, real_sender_id INTEGER, "
                "create_time INTEGER, message_content BLOB, source BLOB, "
                "packed_info_data BLOB, sort_seq INTEGER, status INTEGER, origin_source INTEGER)"
            )
            conn.execute(
                f'INSERT INTO "{table}" VALUES(1,10,1,2,1,?,NULL,NULL,10,2,1)',
                (b"old",),
            )
            conn.commit()
            conn.close()

            class FakeDB:
                def _message_dbs(self):
                    return ["message/message_1.db"]

                def _open(self, rel):
                    result = sqlite3.connect(path)
                    result.row_factory = sqlite3.Row
                    return result

                def _msg_row_to_dict(self, row):
                    return {
                        "local_id": row["local_id"], "type": "文本",
                        "create_time": row["create_time"],
                        "sort_seq": row["sort_seq"], "content": "ignored",
                    }

            db = FakeDB()
            baseline, rel = bridge._latest_sort_sequence(db, receiver)
            self.assertEqual((baseline, rel), (10, "message/message_1.db"))
            conn = sqlite3.connect(path)
            conn.executemany(
                f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                [
                    (2, 20, 1, 2, 2, b"new text\n", None, None, 11, 3, 2),
                    (3, 0, 1, 2, 3, b"new text\n", None, None, 12, 1, 1),
                    (4, 40, 1, 2, 4, b"new text\n", None, None, 13, 2, 1),
                ],
            )
            conn.commit()
            conn.close()
            rows, _ = bridge._send_readback_rows(db, receiver, baseline, rel)
            self.assertEqual([row["sort_seq"] for row in rows], [13])
            readback = bridge._verify_new_text(
                db, receiver, "new text", baseline, rel, timeout=1
            )
            self.assertEqual(readback["sort_seq"], 13)
            self.assertEqual(readback["local_id"], 4)
            self.assertEqual(readback["server_id"], 40)
            self.assertEqual(readback["origin_source"], 1)
            self.assertEqual(readback["status"], 2)
            self.assertEqual(readback["pollCount"], 1)

    def test_message_changes_uses_sort_seq_cursor_and_bounded_page(self):
        receiver = "wxid_fixture"
        table = bridge._message_table_name(receiver)
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "message.db"
            conn = sqlite3.connect(path)
            conn.execute(
                f'CREATE TABLE "{table}" ('
                "local_id INTEGER, local_type INTEGER, real_sender_id INTEGER, "
                "create_time INTEGER, message_content BLOB, source BLOB, "
                "packed_info_data BLOB, sort_seq INTEGER)"
            )
            conn.executemany(
                f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,?)',
                [(1, 1, 2, 100, b"first", None, None, 10),
                 (2, 1, 2, 101, b"second", None, None, 11),
                 (3, 1, 2, 102, b"third", None, None, 12)],
            )
            conn.commit()
            conn.close()

            class FakeDB:
                def _message_dbs(self):
                    return ["message/message_1.db"]

                def _open(self, rel):
                    result = sqlite3.connect(path)
                    result.row_factory = sqlite3.Row
                    return result

                def _msg_row_to_dict(self, row):
                    return {
                        "local_id": row["local_id"], "type": "文本",
                        "create_time": row["create_time"],
                        "sort_seq": row["sort_seq"], "content": row["message_content"].decode(),
                    }

            result = bridge.message_changes(FakeDB(), {
                "chatId": receiver, "afterSeq": "s:10", "limit": 1,
            })
            self.assertEqual(result["count"], 1)
            self.assertEqual(result["data"][0]["sort_seq"], 11)
            self.assertEqual(result["nextCursor"], "s:11")
            self.assertTrue(result["hasMore"])
            self.assertEqual(result["watermark"], "s:12")

    def test_attachment_metadata_never_returns_payload_bytes(self):
        receiver = "wxid_fixture"
        table = bridge._message_table_name(receiver)
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "message.db"
            conn = sqlite3.connect(path)
            conn.execute(
                f'CREATE TABLE "{table}" ('
                "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
                "real_sender_id INTEGER, create_time INTEGER, message_content BLOB, "
                "source BLOB, packed_info_data BLOB, compress_content BLOB, sort_seq INTEGER)"
            )
            payload = b'<image md5="0123456789abcdef0123456789abcdef">bytes</image>'
            conn.execute(
                f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,?,?,?)',
                (9, 3, 99, 2, 900, payload, b"src", b"packed", b"compressed", 90),
            )
            conn.execute(
                f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,?,?,?)',
                (10, 1, 100, 2, 901, b"text", None, None, None, 91),
            )
            conn.commit()
            conn.close()

            class FakeDB:
                def _message_dbs(self):
                    return ["message/message_1.db"]

                def _open(self, rel):
                    result = sqlite3.connect(path)
                    result.row_factory = sqlite3.Row
                    return result

                @staticmethod
                def _msg_type_name(value):
                    return {1: "文本", 3: "图片"}.get(int(value), f"type:{value}")

            result = bridge.attachments(FakeDB(), {"chatId": receiver, "limit": 10})
            self.assertEqual(result["count"], 1)
            item = result["data"][0]
            self.assertEqual(item["type"], "图片")
            self.assertEqual(item["payloadMd5"], "0123456789abcdef0123456789abcdef")
            self.assertEqual(item["sizeBytes"], len(payload))
            self.assertTrue(item["metadataOnly"])
            self.assertFalse(item["downloadable"])
            self.assertNotIn("content", item)
            self.assertNotIn("payload", item)

    def test_exact_target_lookup_does_not_build_chat_list(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "contact.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE contact(username TEXT, alias TEXT, nick_name TEXT, remark TEXT)"
            )
            conn.execute(
                "INSERT INTO contact VALUES('wxid_fixture','','Fixture Name','')"
            )
            conn.commit()
            conn.close()

            class FakeDB:
                unkeyed = []
                _db_files = [("contact/contact.db", str(path), None)]

                def _open(self, rel):
                    result = sqlite3.connect(path)
                    result.row_factory = sqlite3.Row
                    return result

            self.assertEqual(
                bridge.resolve_send_target(FakeDB(), "wxid_fixture"),
                {
                    "query": "Fixture Name", "expectedName": "Fixture Name",
                    "alwaysSearch": False, "uniqueDisplay": True,
                },
            )

    def test_alias_search_keeps_display_name_for_final_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "contact.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE contact(username TEXT, alias TEXT, nick_name TEXT, remark TEXT)"
            )
            conn.execute(
                "INSERT INTO contact VALUES('wxid_fixture','public_alias','Display Name','')"
            )
            conn.commit()
            conn.close()

            class FakeDB:
                unkeyed = []
                _db_files = [("contact/contact.db", str(path), None)]

                def _open(self, rel):
                    result = sqlite3.connect(path)
                    result.row_factory = sqlite3.Row
                    return result

            # The 微信号 is one more thing to search by, never a title that proves
            # who is open: no "expectedNames" here.
            self.assertEqual(
                bridge.resolve_send_target(FakeDB(), "wxid_fixture"),
                {
                    "query": "Display Name", "expectedName": "Display Name",
                    "alwaysSearch": False, "uniqueDisplay": True,
                    "fallbackQueries": ["public_alias"],
                },
            )

    def _custom_id_db(self, directory, rows):
        path = pathlib.Path(directory) / "contact.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE contact(username TEXT, alias TEXT, nick_name TEXT, remark TEXT)")
        conn.executemany("INSERT INTO contact VALUES(?,?,?,?)", rows)
        conn.commit()
        conn.close()

        class FakeDB:
            unkeyed = []
            _db_files = [("contact/contact.db", str(path), None)]

            def _open(self, rel):
                result = sqlite3.connect(path)
                result.row_factory = sqlite3.Row
                return result

        return FakeDB()

    def test_custom_wechat_id_classification(self):
        self.assertEqual(bridge.custom_wechat_id("sample-3"), "sample-3")
        self.assertEqual(bridge.custom_wechat_id("A1000000001"), "A1000000001")
        for bad in ("wxid_abc123", "gh_abc123", "1@chatroom", "filehelper", "weixin", "",
                    None, "12345678", "ab", "a" * 21, "has space", "名字abcd"):
            self.assertEqual(bridge.custom_wechat_id(bad), "", repr(bad))

    def test_duplicate_name_custom_id_searches_by_id_only_for_profile_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._custom_id_db(directory, [
                ("sample-3", "", "Halo", ""),
                ("wxid_other1", "", "Halo", ""),
                ("wxid_other2", "", "", "Halo"),
            ])
            # Message sends keep refusing: no profile-card check follows them.
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "sample-3")
            self.assertEqual(
                bridge.resolve_send_target(db, "sample-3", allow_id_search=True),
                {
                    "query": "sample-3", "expectedName": "Halo",
                    "alwaysSearch": True, "idSearch": True,
                    "verifyProfileId": "sample-3",
                },
            )
            # An auto-assigned wxid_ is not searchable: still ambiguous.
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "wxid_other1", allow_id_search=True)

    def test_custom_id_search_refuses_when_id_clashes_or_alias_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._custom_id_db(directory, [
                ("sample-3", "", "Halo", ""),
                ("wxid_other1", "sample-3", "Halo", ""),
            ])
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "sample-3", allow_id_search=True)
        with tempfile.TemporaryDirectory() as directory:
            db = self._custom_id_db(directory, [
                ("custom-user", "", "", ""),
            ])
            # No display name at all: nothing to verify the opened chat against.
            with self.assertRaises(ValueError):
                bridge.resolve_send_target(db, "custom-user", allow_id_search=True)
        with tempfile.TemporaryDirectory() as directory:
            db = self._custom_id_db(directory, [
                ("custom-user", "own_alias", "Halo", ""),
                ("wxid_other1", "", "Halo", ""),
            ])
            # A unique alias keeps the existing alias search (unchanged result).
            self.assertEqual(
                bridge.resolve_send_target(db, "custom-user", allow_id_search=True),
                {"query": "own_alias", "expectedName": "Halo", "alwaysSearch": True},
            )

    def test_unique_display_unchanged_with_id_search(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._custom_id_db(directory, [("sample-3", "", "Halo", "")])
            self.assertEqual(
                bridge.resolve_send_target(db, "sample-3", allow_id_search=True),
                {"query": "Halo", "expectedName": "Halo", "alwaysSearch": False, "uniqueDisplay": True},
            )

    def test_search_does_not_accept_one_unrelated_result(self):
        class Control:
            AutomationId = "search_item_1"
            Name = "Unrelated"

            def GetChildren(self):
                return []

        class SearchList:
            def GetChildren(self):
                return [Control()]

        class Driver:
            def _find_search_list(self, timeout):
                return SearchList()

        with self.assertRaises(RuntimeError):
            bridge._find_exact_search_item(
                Driver(), "public_alias", "Display Name", timeout=0.01
            )


class FileFetchTests(unittest.TestCase):
    """Read-only /v1/files: md5/size-verified lookup under msg/file only."""

    CHAT = "90000000004@chatroom"
    FILE_TYPE = (6 << 32) | 49

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self._tmp.name)
        self.account_dir = self.base / "xwechat_files" / "wxid_fixture_ab12"
        self.file_root = self.account_dir / "msg" / "file"
        self.msg_time = int(time.mktime((2026, 10, 20, 12, 0, 0, 0, 0, -1)))
        self.month = time.strftime("%Y-%m", time.localtime(self.msg_time))
        self.month_dir = self.file_root / self.month
        self.month_dir.mkdir(parents=True)
        self.db_path = self.base / "message.db"
        self.table = bridge._message_table_name(self.CHAT)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            f'CREATE TABLE "{self.table}" (local_id INTEGER PRIMARY KEY, local_type INTEGER, '
            "server_id INTEGER, real_sender_id INTEGER, create_time INTEGER, "
            "message_content BLOB, source BLOB, packed_info_data BLOB, "
            "compress_content BLOB, sort_seq INTEGER)"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def _db(self):
        db_path = self.db_path

        class FakeDB:
            def _message_dbs(self):
                return ["message/message_0.db"]

            def _open(self, rel):
                conn = sqlite3.connect(db_path)
                conn.row_factory = sqlite3.Row
                return conn

            @staticmethod
            def _msg_type_name(value):
                value = int(value)
                if value == 1:
                    return "文本"
                return "文件/链接/卡片" if (value & 0xFF) == 49 else f"type:{value}"

        db = FakeDB()
        db.account_dir = str(self.account_dir)
        return db

    @staticmethod
    def _appmsg(title, md5=None, total=None, app_type=6):
        from xml.sax.saxutils import escape

        total_xml = f"<totallen>{total}</totallen>" if total is not None else ""
        md5_xml = f"<md5>{md5}</md5>" if md5 else "<md5 />"
        return (
            'Alex0101:\n<?xml version="1.0"?>\n<msg><appmsg appid="" sdkver="0">'
            f"<title>{escape(title)}</title><type>{app_type}</type>"
            f"<appattach>{total_xml}<fileext>x</fileext></appattach>{md5_xml}"
            "</appmsg><fromusername>Alex0101</fromusername></msg>"
        ).encode("utf-8")

    def _insert(self, local_id, content, local_type=None, create_time=None):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            f'INSERT INTO "{self.table}" VALUES(?,?,?,?,?,?,?,?,?,?)',
            (local_id, self.FILE_TYPE if local_type is None else local_type, local_id * 10,
             2781, create_time or self.msg_time, content, None, None, None, local_id * 1000),
        )
        conn.commit()
        conn.close()

    def _lookup(self, local_id, chat_id=None):
        return bridge.file_lookup(self._db(), {"chatId": chat_id or self.CHAT, "localId": local_id})

    def test_file_lookup_matches_md5_and_resolves_duplicate_name_variants(self):
        old, new = b"quote sheet v1", b"quote sheet v2 (updated)"
        # Same size as the wanted copy, different bytes: only md5 can tell them apart.
        decoy = b"quote sheet v2 (UPDATED)"
        self.assertEqual(len(decoy), len(new))
        (self.month_dir / "渠道报价群.xlsx").write_bytes(decoy)
        (self.month_dir / "渠道报价群(1).xlsx").write_bytes(old)
        (self.month_dir / "渠道报价群(2).xlsx").write_bytes(new)
        content_old = self._appmsg("渠道报价群.xlsx", hashlib.md5(old).hexdigest(), len(old))
        try:
            import zstandard

            content_old = zstandard.ZstdCompressor().compress(content_old)
        except ImportError:
            pass
        self._insert(9, content_old)
        self._insert(22, self._appmsg("渠道报价群.xlsx", hashlib.md5(new).hexdigest(), len(new)))
        with mock.patch.object(bridge, "database", return_value=self._db()):
            result = bridge.execute("file_lookup", {"chatId": self.CHAT, "localId": 22})
        self.assertTrue(result["found"])
        self.assertEqual(result["storedName"], "渠道报价群(2).xlsx")
        self.assertEqual(result["fileName"], "渠道报价群.xlsx")
        self.assertEqual(result["matchedBy"], "md5")
        self.assertEqual(result["md5"], hashlib.md5(new).hexdigest())
        self.assertEqual(result["sizeBytes"], len(new))
        self.assertEqual((result["chatId"], result["localId"]), (self.CHAT, 22))
        earlier = self._lookup(9)
        self.assertTrue(earlier["found"])
        self.assertEqual(earlier["storedName"], "渠道报价群(1).xlsx")
        data, md5, sha256 = gateway.read_verified_message_file(result)
        self.assertEqual(data, new)
        self.assertEqual(sha256, hashlib.sha256(new).hexdigest())

    def test_file_lookup_searches_adjacent_month(self):
        payload = b"%PDF-1.7 fixture"
        next_month = bridge._file_month_dirs(self.msg_time)[2]
        (self.file_root / next_month).mkdir()
        (self.file_root / next_month / "report.pdf").write_bytes(payload)
        self._insert(5, self._appmsg("report.pdf", hashlib.md5(payload).hexdigest(), len(payload)))
        result = self._lookup(5)
        self.assertTrue(result["found"])
        self.assertEqual(result["month"], next_month)

    def test_file_lookup_refuses_md5_mismatch(self):
        (self.month_dir / "报价.xlsx").write_bytes(b"12345")
        self._insert(3, self._appmsg("报价.xlsx", hashlib.md5(b"54321").hexdigest(), 5))
        result = self._lookup(3)
        self.assertFalse(result["found"])
        self.assertEqual((result["status"], result["reason"]), (404, "checksum_mismatch"))
        self.assertNotIn("path", result)

    def test_file_lookup_reports_not_downloaded(self):
        self._insert(4, self._appmsg("missing.pdf", "0" * 32, 10))
        result = self._lookup(4)
        self.assertFalse(result["found"])
        self.assertEqual((result["status"], result["reason"]), (404, "not_downloaded"))
        self.assertIn(self.month, result["searchedMonths"])

    def test_file_lookup_size_only_duplicates_must_be_unique(self):
        (self.month_dir / "a.txt").write_bytes(b"11111")
        (self.month_dir / "a(1).txt").write_bytes(b"22222")
        self._insert(6, self._appmsg("a.txt", None, 5))
        result = self._lookup(6)
        self.assertFalse(result["found"])
        self.assertEqual(result["reason"], "ambiguous")
        (self.month_dir / "a(1).txt").write_bytes(b"222222")
        result = self._lookup(6)
        self.assertTrue(result["found"])
        self.assertEqual((result["storedName"], result["matchedBy"]), ("a.txt", "size"))
        # Byte-identical copies under md5 are the same file, not a guess.
        (self.month_dir / "b.txt").write_bytes(b"same")
        (self.month_dir / "b(1).txt").write_bytes(b"same")
        self._insert(7, self._appmsg("b.txt", hashlib.md5(b"same").hexdigest(), 4))
        result = self._lookup(7)
        self.assertTrue(result["found"])
        self.assertEqual(result["identicalCopies"], 2)

    def test_file_lookup_rejects_path_traversal(self):
        (self.account_dir / "secret.txt").write_bytes(b"secret")
        (self.base / "secret.txt").write_bytes(b"secret")
        digest = hashlib.md5(b"secret").hexdigest()
        for local_id, title in enumerate(
            ["..\\..\\secret.txt", "../../secret.txt", "..", "C:secret.txt"], start=30
        ):
            self._insert(local_id, self._appmsg(title, digest, 6))
            result = self._lookup(local_id)
            self.assertFalse(result["found"], title)
            self.assertEqual(result["reason"], "unsafe_file_name", title)
        (self.month_dir / "evil.txt").mkdir()
        self._insert(40, self._appmsg("evil.txt", digest, 6))
        self.assertEqual(self._lookup(40)["reason"], "unsafe_candidate")
        for chat_id in ("../" + self.CHAT, "..\\x@chatroom", "a/b"):
            with self.assertRaises(ValueError):
                self._lookup(40, chat_id=chat_id)
        outside = self.base / "outside.txt"
        outside.write_bytes(b"secret")
        forged = [
            {"fileRoot": str(self.file_root), "path": str(outside), "md5": digest, "sizeBytes": 6},
            {"fileRoot": str(self.file_root),
             "path": str(self.month_dir / ".." / ".." / ".." / "secret.txt"),
             "md5": digest, "sizeBytes": 6},
            {"fileRoot": str(self.account_dir), "path": str(self.account_dir / "secret.txt"),
             "md5": digest, "sizeBytes": 6},
        ]
        for found in forged:
            with self.assertRaises(gateway.FileFetchError) as error:
                gateway.read_verified_message_file(found)
            self.assertEqual(error.exception.status, 403)

    def test_file_lookup_refuses_oversize_files(self):
        self._insert(11, self._appmsg("big.zip", "0" * 32, bridge.FILE_FETCH_MAX_BYTES + 1))
        result = self._lookup(11)
        self.assertEqual((result["status"], result["reason"]), (413, "too_large"))
        payload = b"x" * 16
        (self.month_dir / "big2.zip").write_bytes(payload)
        self._insert(12, self._appmsg("big2.zip", hashlib.md5(payload).hexdigest(), None))
        with mock.patch.object(bridge, "FILE_FETCH_MAX_BYTES", 8):
            result = self._lookup(12)
        self.assertEqual((result["status"], result["reason"]), (413, "too_large"))
        found = {"fileRoot": str(self.file_root), "path": str(self.month_dir / "big2.zip"),
                 "md5": hashlib.md5(payload).hexdigest(), "sizeBytes": 16}
        with self.assertRaises(gateway.FileFetchError) as error:
            gateway.read_verified_message_file(found, max_bytes=8)
        self.assertEqual(error.exception.status, 413)

    def test_file_lookup_refuses_non_file_messages(self):
        self._insert(13, b"plain text", local_type=1)
        self._insert(14, self._appmsg("link title", None, None, app_type=5), local_type=(5 << 32) | 49)
        self._insert(15, b"<msg><img md5=\"0123456789abcdef0123456789abcdef\" /></msg>", local_type=3)
        for local_id in (13, 14, 15):
            result = self._lookup(local_id)
            self.assertEqual((result["status"], result["reason"]), (404, "not_file_message"))
        self.assertEqual(self._lookup(99)["reason"], "message_not_found")
        with self.assertRaises(ValueError):
            self._lookup(0)

    def test_attachments_mark_verified_files_downloadable_without_paths(self):
        payload = b"verified bytes"
        (self.month_dir / "ok.xlsx").write_bytes(payload)
        self._insert(21, self._appmsg("ok.xlsx", hashlib.md5(payload).hexdigest(), len(payload)))
        self._insert(22, self._appmsg("absent.xlsx", "1" * 32, 3))
        self._insert(23, b"text", local_type=1)
        result = bridge.attachments(self._db(), {"chatId": self.CHAT, "limit": 10})
        items = {item["localId"]: item for item in result["data"]}
        self.assertEqual(sorted(items), [21, 22])
        ok = items[21]
        self.assertTrue(ok["downloadable"])
        self.assertEqual(ok["fileName"], "ok.xlsx")
        self.assertEqual(ok["file"]["sizeBytes"], len(payload))
        self.assertEqual(ok["file"]["md5"], hashlib.md5(payload).hexdigest())
        self.assertEqual(ok["file"]["fetch"], f"/v1/files?chatId={self.CHAT}&localId=21")
        self.assertEqual(ok["sizeBytes"], len(self._appmsg("ok.xlsx", hashlib.md5(payload).hexdigest(), len(payload))))
        self.assertFalse(items[22]["downloadable"])
        self.assertEqual(items[22]["file"]["reason"], "not_downloaded")
        dumped = json.dumps(result, ensure_ascii=False)
        for secret in (str(self.base), json.dumps(str(self.base))[1:-1], "xwechat_files"):
            self.assertNotIn(secret, dumped)

    def _serve(self, worker):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        state.phase = "connected"
        state._worker = worker
        server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        server.app = state
        server.api_key = "f" * 40
        server.read_api_key = "r" * 40
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def _get(self, server, query, key="r" * 40):
        headers = {"Authorization": "Bearer " + key} if key else {}
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/v1/files?{query}", headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=WAIT) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def test_files_endpoint_serves_verified_bytes_and_maps_refusals(self):
        payload = b"PK\x03\x04 xlsx fixture"
        stored = self.month_dir / "渠道报价群(2).xlsx"
        stored.write_bytes(payload)
        answer = {
            "found": True, "fileName": "渠道报价群.xlsx", "storedName": stored.name,
            "sizeBytes": len(payload), "md5": hashlib.md5(payload).hexdigest(),
            "matchedBy": "md5", "path": str(stored), "fileRoot": str(self.file_root),
            "chatId": self.CHAT, "localId": 22,
        }
        calls = []

        def worker(operation, payload=None, timeout=90):
            calls.append((operation, payload))
            return dict(answer)

        server = self._serve(worker)
        status, headers, body = self._get(server, f"chatId={self.CHAT}&localId=22")
        self.assertEqual(status, 200)
        self.assertEqual(body, payload)
        self.assertEqual(calls, [("file_lookup", {"chatId": self.CHAT, "localId": 22})])
        self.assertEqual(headers["X-File-Sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(headers["X-File-Md5"], hashlib.md5(payload).hexdigest())
        self.assertEqual(
            headers["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn(
            "filename*=UTF-8''%E6%B8%A0%E9%81%93%E6%8A%A5%E4%BB%B7%E7%BE%A4.xlsx",
            headers["Content-Disposition"],
        )
        self.assertTrue(headers["Content-Disposition"].startswith("attachment;"))
        from urllib.parse import unquote

        self.assertEqual(unquote(headers["X-File-Stored-Name"]), stored.name)

        answer.update({"md5": "0" * 32})
        status, _, body = self._get(server, f"chatId={self.CHAT}&localId=22")
        self.assertEqual((status, json.loads(body)["reason"]), (409, "file_changed"))

        answer.clear()
        answer.update({"found": False, "status": 404, "reason": "not_downloaded",
                       "message": "not here", "fileName": "x.pdf", "path": "C:\\leak",
                       "chatId": self.CHAT, "localId": 22})
        status, _, body = self._get(server, f"chatId={self.CHAT}&localId=22")
        refusal = json.loads(body)
        self.assertEqual((status, refusal["reason"]), (404, "not_downloaded"))
        self.assertNotIn("path", refusal)
        self.assertNotIn("leak", body.decode("utf-8"))

        answer.clear()
        outside = self.base / "outside.txt"
        outside.write_bytes(b"secret")
        answer.update({"found": True, "fileName": "outside.txt", "storedName": "outside.txt",
                       "sizeBytes": 6, "md5": hashlib.md5(b"secret").hexdigest(),
                       "matchedBy": "md5", "path": str(outside), "fileRoot": str(self.file_root)})
        status, _, body = self._get(server, f"chatId={self.CHAT}&localId=22")
        self.assertEqual((status, json.loads(body)["reason"]), (403, "outside_file_store"))

        answer.update({"path": str(stored), "fileName": "渠道报价群.xlsx",
                       "sizeBytes": len(payload), "md5": hashlib.md5(payload).hexdigest()})
        with mock.patch.object(gateway, "FILE_FETCH_MAX_BYTES", 4):
            status, _, body = self._get(server, f"chatId={self.CHAT}&localId=22")
        self.assertEqual((status, json.loads(body)["reason"]), (413, "too_large"))

        calls.clear()
        self.assertEqual(self._get(server, f"chatId={self.CHAT}")[0], 400)
        self.assertEqual(self._get(server, "chatId=../etc&localId=1")[0], 400)
        self.assertEqual(self._get(server, f"chatId={self.CHAT}&localId=1", key=None)[0], 401)
        self.assertEqual(calls, [])


class SearchAndPagingFixes20261027Tests(unittest.TestCase):
    """2026-10-27: search endpoint, cursor skip, shard sender names, wxgf streams."""

    def _make_shard(self, directory, tables):
        path = pathlib.Path(directory) / "message_0.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE Name2Id (user_name TEXT, is_session INTEGER)")
        conn.executemany("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?,?,0)",
                         [(6, "wxid_self"), (9, "wxid_peer"), (11, "wxid_member")])
        for user, rows in tables.items():
            table = bridge._message_table_name(user)
            conn.execute(
                f'CREATE TABLE "{table}" ('
                "local_id INTEGER, local_type INTEGER, real_sender_id INTEGER, "
                "create_time INTEGER, message_content BLOB, source BLOB, "
                "packed_info_data BLOB, sort_seq INTEGER)"
            )
            conn.executemany(f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,?)', rows)
        conn.commit()
        conn.close()
        contact = pathlib.Path(directory) / "contact.db"
        conn = sqlite3.connect(contact)
        conn.execute("CREATE TABLE contact (username TEXT, alias TEXT, nick_name TEXT, remark TEXT)")
        conn.executemany("INSERT INTO contact VALUES(?,?,?,?)", [
            ("wxid_peer", "", "Peer", "Peer remark"),
            ("123@chatroom", "", "Quote group", ""),
        ])
        conn.commit()
        conn.close()

        class FakeDB:
            unkeyed = []
            _db_files = [("message/message_0.db", str(path), None),
                         ("contact/contact.db", str(contact), None)]

            def _message_dbs(self):
                return ["message/message_0.db"]

            def _open(self, rel):
                target = contact if rel.startswith("contact") else path
                result = sqlite3.connect(target)
                result.row_factory = sqlite3.Row
                return result

            def _msg_type_name(self, local_type):
                return {1: "文本", 3: "图片", 49: "文件/链接/卡片"}.get(local_type & 0xFFFF, "其他")

            def _msg_row_to_dict(self, row):
                return {
                    "local_id": row["local_id"], "type": "文本",
                    "sender_id": row["real_sender_id"], "sender_username": "wrong-global-map",
                    "create_time": row["create_time"], "sort_seq": row["sort_seq"],
                    "content": "ignored",
                }

        return FakeDB()

    def test_history_cursor_pages_do_not_skip_rows(self):
        rows = [(i, 1, 6, 1000 + i, f"m{i}".encode(), None, None, 10 * i) for i in range(1, 8)]
        with tempfile.TemporaryDirectory() as directory:
            db = self._make_shard(directory, {"wxid_peer": rows})
            seen, cursor = [], 0
            for _ in range(10):
                page = bridge.history_page(db, {"chatId": "wxid_peer", "limit": 2, "cursor": str(cursor)})
                seen.extend(item["local_id"] for item in page["data"])
                if not page["data"] or not page["hasMore"]:
                    break
                cursor = page["nextCursor"]
            self.assertEqual(seen, [1, 2, 3, 4, 5, 6, 7])

    def test_history_pages_never_split_a_shared_sort_seq(self):
        # GW6 (fix 2026-10-28): 9 rows share one sort_seq, like 家人甲 1779711493000
        rows = [(i, 1, 6, 1000 + i, f"m{i}".encode(), None, None, 50) for i in range(1, 10)]
        rows += [(10, 1, 6, 1010, b"m10", None, None, 40), (11, 1, 6, 1011, b"m11", None, None, 60)]
        with tempfile.TemporaryDirectory() as directory:
            db = self._make_shard(directory, {"wxid_peer": rows})
            for limit in (1, 2, 3, 4, 7, 200):
                back, before = [], None
                for _ in range(40):
                    payload = {"chatId": "wxid_peer", "limit": limit}
                    if before:
                        payload["beforeSeq"] = before
                    page = bridge.history_page(db, payload)
                    back.extend(item["local_id"] for item in page["data"])
                    before = page.get("prevCursor")
                    if not page.get("hasMoreBefore", page.get("hasMore")) or not page["data"]:
                        break
                self.assertEqual(sorted(back), list(range(1, 12)), limit)
                self.assertEqual(len(back), 11, limit)
                fwd, cursor = [], "0"
                for _ in range(40):
                    page = bridge.history_page(db, {"chatId": "wxid_peer", "limit": limit, "cursor": cursor})
                    fwd.extend(item["local_id"] for item in page["data"])
                    if not page["data"] or not page["hasMore"]:
                        break
                    cursor = page["nextCursor"]
                self.assertEqual(sorted(fwd), list(range(1, 12)), limit)
                self.assertEqual(len(fwd), 11, limit)
            page = bridge.history_page(db, {"chatId": "wxid_peer", "limit": 2, "beforeSeq": "50"})
            self.assertEqual([item["local_id"] for item in page["data"]], [10])  # plain seq: strictly before

    def test_history_sender_uses_shard_name2id(self):
        rows = [(1, 1, 6, 1001, b"mine", None, None, 10), (2, 1, 9, 1002, b"theirs", None, None, 20)]
        with tempfile.TemporaryDirectory() as directory:
            db = self._make_shard(directory, {"wxid_peer": rows})
            page = bridge.history_page(db, {"chatId": "wxid_peer", "limit": 10})
            by_id = {item["local_id"]: item for item in page["data"]}
            self.assertEqual(by_id[1]["sender_username"], "wxid_self")
            self.assertEqual(by_id[2]["sender_username"], "wxid_peer")
            self.assertEqual(by_id[2]["senderSource"], "shard-name2id")

    def test_search_matches_window_text_and_sender(self):
        now = int(time.time())
        file_xml = "<msg><appmsg><title>报价单.xlsx</title><type>6</type></appmsg></msg>"
        rows_peer = [
            (1, 1, 9, now - 3600, "这是报价".encode(), None, None, 10),
            (2, 49, 9, now - 1800, file_xml.encode(), None, None, 20),
            (3, 1, 9, now - 40 * 86400, "旧报价".encode(), None, None, 5),
        ]
        rows_group = [
            (1, 1, 11, now - 600, "wxid_member:\n群里报价 3 折".encode(), None, None, 30),
            (2, 1, 6, now - 500, "无关".encode(), None, None, 31),
        ]
        with tempfile.TemporaryDirectory() as directory:
            db = self._make_shard(directory, {"wxid_peer": rows_peer, "123@chatroom": rows_group})
            result = bridge.search_messages(db, {"query": "报价"})
            self.assertTrue(result["complete"])
            self.assertEqual(result["totalMatches"], 3)
            self.assertEqual([(i["chatId"], i["local_id"]) for i in result["data"]],
                             [("123@chatroom", 1), ("wxid_peer", 2), ("wxid_peer", 1)])
            self.assertEqual(result["data"][0]["chatName"], "Quote group")
            self.assertEqual(result["data"][0]["sender_username"], "wxid_member")
            only = bridge.search_messages(db, {"query": "报价", "sender": "wxid_member"})
            self.assertEqual([i["local_id"] for i in only["data"]], [1])
            scoped = bridge.search_messages(db, {"query": "报价", "chatId": "wxid_peer",
                                                 "after": now - 50 * 86400})
            self.assertEqual(sorted(i["local_id"] for i in scoped["data"]), [1, 2, 3])
            with self.assertRaises(ValueError):
                bridge.search_messages(db, {})
            with self.assertRaises(ValueError):
                bridge.search_messages(db, {"query": "x", "after": 1, "before": 1 + 400 * 86400})

    def test_wxgf_primary_stream_skips_small_mask_stream(self):
        def stream(size):
            vps = b"\x00\x00\x00\x01" + bytes([32 << 1, 1]) + b"\x0c" * 4
            body = b"\x00\x00\x00\x01" + bytes([19 << 1, 1]) + b"\xaa" * size
            return vps + body
        mask, picture = stream(20), stream(500)
        data = b"wxgf" + b"\x00" * 20 + mask + picture
        self.assertEqual(bridge._wxgf_primary_hevc(data), picture)
        single = b"wxgf" + b"\x00" * 8 + b"\x00\x00\x00\x01" + bytes([34 << 1, 1]) + stream(30)
        self.assertEqual(bridge._wxgf_primary_hevc(single), single[12:])
        self.assertIsNone(bridge._wxgf_primary_hevc(b"wxgf no start code"))


class TrimmedNameTests(unittest.TestCase):
    """2026-10-30: Weixin shows the remark 「测试员 abc 」 trimmed in search results and chat
    titles; the exact comparison never matched, so these contacts were 'not found'."""

    def _db(self, directory, rows):
        path = pathlib.Path(directory) / "contact.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE contact(username TEXT, alias TEXT, nick_name TEXT, remark TEXT)")
        conn.executemany("INSERT INTO contact VALUES(?,?,?,?)", rows)
        conn.commit()
        conn.close()

        class FakeDB:
            unkeyed = []
            _db_files = [("contact/contact.db", str(path), None)]

            def _open(self, rel):
                result = sqlite3.connect(path)
                result.row_factory = sqlite3.Row
                return result
        return FakeDB()

    def test_norm_name(self):
        self.assertEqual(bridge._norm_name(" 测试员 abc "), "测试员 abc")
        self.assertEqual(bridge._norm_name("2\u20e3\ufe0f群"), "2\u20e3群")
        self.assertNotEqual(bridge._norm_name("测试员 abc"), bridge._norm_name("测试员  abc"))

    def test_trailing_space_remark_stays_unique_target(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Nick", "测试员 abc "), ("wxid_b", "", "Other", "测试员")])
            # Sends and profile writes alike: the untrimmed remark stays the target, the
            # nickname (nobody else has it) is a second title and a second search query.
            for profile_write in (False, True):
                self.assertEqual(bridge.resolve_send_target(db, "wxid_a", allow_id_search=profile_write), {
                    "query": "测试员 abc ", "expectedName": "测试员 abc ", "alwaysSearch": False, "uniqueDisplay": True,
                    "expectedNames": ["测试员 abc ", "Nick"], "fallbackQueries": ["Nick"]})

    def test_common_remark_gets_nickname_and_alias_fallback_for_sends_and_profile_writes(self):
        """Sends got the fallbacks on 2026-12-01.  What keeps them safe is that a fallback only
        changes what is typed: tests/test_send_identity.py checks which rows may be clicked."""
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "oops_id", "Oops", "abc"), ("wxid_b", "", "abc fan", "abc x")])
            for profile_write in (False, True):
                target = bridge.resolve_send_target(db, "wxid_a", allow_id_search=profile_write)
                self.assertEqual((target["query"], target["expectedName"]), ("abc", "abc"))
                self.assertEqual(target["fallbackQueries"], ["Oops", "oops_id"])

    def test_remark_ending_in_a_period_is_also_searched_without_it(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Nick", "Fixture Moon.")])
            target = bridge.resolve_send_target(db, "wxid_a")
            self.assertEqual((target["query"], target["fallbackQueries"]),
                             ("Fixture Moon.", ["Fixture Moon", "Nick"]))

    def test_trimmed_duplicate_is_not_searched_by_name(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Nick", "测试员 abc "), ("wxid_b", "", "Other", "测试员 abc")])
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "wxid_a")


class FriendOnlyNameTests(unittest.TestCase):
    """2026-10-30 「Dana」: a friend shares the name only with a group member who is not a
    friend (local_type 3) and has no chat session; search lists only the friend, so a
    profile-dialog write may search by the name (the card's 微信号 is still checked)."""

    def _db(self, directory, rows, sessions=(), with_session_db=True):
        base = pathlib.Path(directory)
        path = base / "contact.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE contact(username TEXT, alias TEXT, nick_name TEXT, remark TEXT, local_type INTEGER)")
        conn.executemany("INSERT INTO contact VALUES(?,?,?,?,?)", rows)
        conn.commit()
        conn.close()
        spath = base / "session.db"
        conn = sqlite3.connect(spath)
        conn.execute("CREATE TABLE SessionTable(username TEXT)")
        conn.executemany("INSERT INTO SessionTable VALUES(?)", [(u,) for u in sessions])
        conn.commit()
        conn.close()
        files = [("contact/contact.db", str(path), None)]
        if with_session_db:
            files.append(("session/session.db", str(spath), None))
        paths = {rel: p for rel, p, _ in files}

        class FakeDB:
            unkeyed = []
            _db_files = files

            def _open(self, rel):
                result = sqlite3.connect(paths[rel])
                result.row_factory = sqlite3.Row
                return result
        return FakeDB()

    def test_profile_write_searches_name_shared_only_with_stranger(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Dana", "", 1), ("wxid_b", "", "Dana", "", 3)])
            target = bridge.resolve_send_target(db, "wxid_a", allow_id_search=True)
            self.assertEqual(target["query"], "Dana")
            self.assertEqual(target["expectedName"], "Dana")
            self.assertTrue(target["friendOnlyName"])
            self.assertTrue(target["alwaysSearch"])          # never reuse an open chat titled Dana
            self.assertNotIn("uniqueDisplay", target)
            # message sends stay strict
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "wxid_a")

    def test_trimmed_stranger_clash_also_allowed(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Nick", "Dana ", 1), ("wxid_b", "", "Dana", "", 3)])
            self.assertTrue(bridge.resolve_send_target(db, "wxid_a", allow_id_search=True)["friendOnlyName"])

    def test_stranger_with_session_stays_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Dana", "", 1), ("wxid_b", "", "Dana", "", 3)],
                          sessions=["wxid_b"])
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "wxid_a", allow_id_search=True)

    def test_two_friends_with_same_name_stay_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Dana", "", 1), ("wxid_b", "", "Dana", "", 1)])
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "wxid_a", allow_id_search=True)

    def test_other_kinds_or_no_session_db_stay_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Dana", "", 1), ("dana@chatroom", "", "Dana", "", 2)])
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "wxid_a", allow_id_search=True)
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Dana", "", 1), ("wxid_b", "", "Dana", "", 3)],
                          with_session_db=False)
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "wxid_a", allow_id_search=True)

    def test_session_db_open_failure_stays_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Dana", "", 1), ("wxid_b", "", "Dana", "", 3)])
            real_open = db._open

            def broken(rel):
                if rel.endswith("session.db"):
                    raise sqlite3.DatabaseError("file is not a database")
                return real_open(rel)
            db._open = broken
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "wxid_a", allow_id_search=True)
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Dana", "", 1), ("wxid_b", "", "Dana", "", 3)])
            db.unkeyed = ["session/session.db"]
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "wxid_a", allow_id_search=True)

    def test_target_must_be_a_friend(self):
        with tempfile.TemporaryDirectory() as directory:
            db = self._db(directory, [("wxid_a", "", "Dana", "", 3), ("wxid_b", "", "Dana", "", 3)])
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(db, "wxid_a", allow_id_search=True)

    def test_contact_db_without_local_type_stays_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "contact.db"
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE contact(username TEXT, alias TEXT, nick_name TEXT, remark TEXT)")
            conn.executemany("INSERT INTO contact VALUES(?,?,?,?)", [("wxid_a", "", "Dana", ""), ("wxid_b", "", "Dana", "")])
            conn.commit()
            conn.close()

            class FakeDB:
                unkeyed = []
                _db_files = [("contact/contact.db", str(path), None)]

                def _open(self, rel):
                    result = sqlite3.connect(path)
                    result.row_factory = sqlite3.Row
                    return result
            with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
                bridge.resolve_send_target(FakeDB(), "wxid_a", allow_id_search=True)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# wechat-agent (2026-10-27): agentx reads, multi-shard history, pin/remark
# ledger.  Fixture: two message shards (message_0 = newest, message_1 = older)
# with *different* Name2Id rowids for the same users, like the live profile.
# ---------------------------------------------------------------------------
import importlib as _importlib
from urllib.parse import quote as _quote

sys.path.insert(0, str(ROOT.parent))
agentx_reads = _importlib.import_module("agentx_reads")


def _pb_key(field, wire):
    value = (field << 3) | wire
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _pb_varint(field, value):
    out = bytearray(_pb_key(field, 0))
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _pb_len(field, data):
    data = data.encode("utf-8") if isinstance(data, str) else data
    return _pb_key(field, 2) + _pb_varint(0, len(data))[1:] + data


T = 2_000_000_000
H = 3600
D = 86400
MSG_COLUMNS = ("local_id INTEGER, local_type INTEGER, real_sender_id INTEGER, create_time INTEGER, "
               "message_content BLOB, source BLOB, packed_info_data BLOB, sort_seq INTEGER")


def _build_agentx_profile(directory):
    base = pathlib.Path(directory)
    contact = base / "contact.db"
    conn = sqlite3.connect(contact)
    conn.execute(
        "CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, local_type INTEGER, alias TEXT, "
        "flag INTEGER, verify_flag INTEGER, delete_flag INTEGER, remark TEXT, nick_name TEXT, "
        "quan_pin TEXT, pin_yin_initial TEXT, remark_quan_pin TEXT, remark_pin_yin_initial TEXT, "
        "description TEXT, chat_room_notify INTEGER, extra_buffer BLOB)"
    )
    labels_extra = _pb_varint(2, 2) + _pb_len(4, "签名") + _pb_len(5, "CN") + _pb_len(30, "1,3")
    rows = [
        (1, "wxid_self", 1, "me", 3, 0, 0, "", "示例用户", "example_user", "SLYH", "", "", "", 0, None),
        (2, "wxid_peer", 1, "peeralias", 0x803, 0, 0, "家人甲", "Casey", "casey", "C", "jiarenjia", "JRJ", "desc", 0, labels_extra),
        (3, "wxid_done", 1, "", 3, 0, 0, "Done", "done", "done", "D", "done", "D", "", 0, None),
        (4, "wxid_stranger", 3, "", 0, 0, 0, "", "Stranger", "stranger", "S", "", "", "", 0, None),
        (5, "123@chatroom", 2, "", 0x802, 0, 0, "", "Work group", "workgroup", "WG", "", "", "", 0, None),
        (6, "gh_news", 1, "", 3, 8, 0, "", "News", "news", "N", "", "", "", 0, None),
        (7, "wxid_bad", 1, "", 3, 0, 0, "Bad", "bad", "bad", "B", "", "", "", 0, b"\xff\xff"),
        (8, "456@chatroom", 2, "", 2, 0, 0, "", "Quiet group", "quiet", "Q", "", "", "", 1, None),
    ]
    conn.executemany("INSERT INTO contact VALUES(" + ",".join("?" * 16) + ")", rows)
    conn.execute("CREATE TABLE contact_label (label_id_ INTEGER, label_name_ TEXT, sort_order_ INTEGER)")
    conn.executemany("INSERT INTO contact_label VALUES(?,?,?)", [(1, "家人", 1), (3, "好友们", 3)])
    conn.execute("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, owner TEXT, ext_buffer BLOB)")
    room_ext = _pb_len(1, _pb_len(1, "wxid_self") + _pb_len(2, "小示")) + _pb_len(1, _pb_len(1, "wxid_peer"))
    conn.executemany("INSERT INTO chat_room VALUES(?,?,?,?)",
                     [(10, "123@chatroom", "wxid_peer", room_ext), (11, "456@chatroom", "wxid_done", None)])
    conn.execute("CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER)")
    conn.executemany("INSERT INTO chatroom_member VALUES(?,?)",
                     [(10, 1), (10, 2), (10, 4), (11, 1), (11, 3), (11, 2)])
    conn.commit()
    conn.close()
    session = base / "session.db"
    conn = sqlite3.connect(session)
    conn.execute("CREATE TABLE SessionTable (username TEXT, unread_count INTEGER, is_hidden INTEGER, "
                 "last_timestamp INTEGER, sort_timestamp INTEGER)")
    conn.executemany("INSERT INTO SessionTable VALUES(?,?,?,?,?)", [
        ("wxid_peer", 2, 0, T - 4 * H, T - 4 * H),
        ("wxid_done", 0, 0, T - 5 * H, T - 5 * H),
        ("wxid_stranger", 1, 0, T - 6 * H, T - 6 * H),
        ("123@chatroom", 3, 0, T - 10 * H, T - 10 * H),
        ("456@chatroom", 1, 0, T - 1 * H, T - 1 * H),
        ("gh_news", 9, 0, T - 1 * H, T - 1 * H),
        ("filehelper", 0, 0, T - 1 * H, T - 1 * H),
    ])
    conn.commit()
    conn.close()

    def shard(name, name2id, tables, start):
        path = base / name
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE TimeStamp (timestamp INTEGER)")
        conn.execute("INSERT INTO TimeStamp VALUES(?)", (start,))
        conn.execute("CREATE TABLE Name2Id (user_name TEXT, is_session INTEGER)")
        conn.executemany("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?,?,0)", name2id)
        for user, rows in tables.items():
            table = bridge._message_table_name(user)
            conn.execute(f'CREATE TABLE "{table}" ({MSG_COLUMNS})')
            conn.executemany(f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,?)',
                             [(i, t, s, ct, c.encode() if isinstance(c, str) else c,
                               src.encode() if isinstance(src, str) else src, None, ct * 1000 + i)
                              for i, t, s, ct, c, src in rows])
        conn.commit()
        conn.close()
        return path

    quote_xml = ("wxid_peer:\n<msg><appmsg><title>ok</title><type>57</type><refermsg>"
                 "<fromusr>123@chatroom</fromusr><chatusr>wxid_self</chatusr></refermsg></appmsg></msg>")
    newest = shard("message_0.db", [(6, "wxid_self"), (9, "wxid_peer"), (11, "wxid_stranger"), (12, "wxid_done")], {
        "wxid_peer": [
            (1, 1, 6, T - 3 * D, "mine recent", None),
            (2, 1, 9, T - 10 * H, "hello?", None),
            (3, 1, 9, T - 5 * H, "are you there", None),
            (4, 10000, 0, T - 4 * H, "pat", None),
        ],
        "wxid_done": [(1, 1, 12, T - 6 * H, "question", None), (2, 1, 6, T - 5 * H, "answer", None),
                      (3, (62 << 32) | 49, 12, T - 4 * H, "<msg><appmsg><title>pat</title><type>62</type></appmsg></msg>", None)],
        "wxid_stranger": [(1, 1, 11, T - 6 * H, "hi stranger", None)],
        "123@chatroom": [
            (1, 1, 6, T - 2 * D, "my msg", None),
            (2, 1, 9, T - 1 * D, "wxid_peer:\nhey @小示 look", None),
            (3, 1, 11, T - 20 * H, "wxid_stranger:\nunrelated",
             "<msgsource><atuserlist>wxid_other</atuserlist></msgsource>"),
            (4, 49 | (57 << 32), 9, T - 10 * H, quote_xml, None),
        ],
        "456@chatroom": [(1, 1, 12, T - 1 * H, "wxid_done:\nnow please",
                          "<msgsource><atuserlist><![CDATA[wxid_self]]></atuserlist></msgsource>")],
    }, T - 30 * D)
    older = shard("message_1.db", [(2, "wxid_self"), (5, "wxid_peer")], {
        "wxid_peer": [
            (1, 1, 2, T - 100 * D, "old mine", None),
            (2, 1, 5, T - 99 * D, "old theirs", None),
            (3, 10000, 0, T - 98 * D, "system", None),
        ],
        "123@chatroom": [(1, 1, 5, T - 5 * D, "wxid_peer:\n@示例用户 old",
                          "<msgsource><atuserlist>wxid_self</atuserlist></msgsource>")],
    }, T - 400 * D)
    files = {
        "contact\\contact.db": contact, "session\\session.db": session,
        "message\\message_0.db": newest, "message\\message_1.db": older,
    }

    class FakeDB:
        wxid = "wxid_self"
        unkeyed = []
        _db_files = [(rel, str(path), 0) for rel, path in files.items()]

        def _message_dbs(self):
            return ["message\\message_0.db", "message\\message_1.db"]

        def _open(self, rel):
            result = sqlite3.connect(files[rel])
            result.row_factory = sqlite3.Row
            return result

        def _msg_type_name(self, local_type):
            return {1: "文本", 3: "图片", 49: "文件/链接/卡片", 10000: "系统消息"}.get(local_type & 0xFFFF, "其他")

        def _msg_row_to_dict(self, row):
            return {"local_id": row["local_id"], "type": "文本", "sender_id": row["real_sender_id"],
                    "sender_username": "wrong-global-map", "create_time": row["create_time"],
                    "sort_seq": row["sort_seq"], "content": "ignored"}

    return FakeDB(), files


class AgentxReads20261027Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db, self.files = _build_agentx_profile(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_stats_span_every_shard_with_per_shard_self_ids(self):
        stats = agentx_reads.collect_stats(self.db, ["wxid_peer", "nobody"])
        peer = stats["wxid_peer"]
        self.assertEqual((peer["n"], peer["nSelf"]), (5, 2))
        self.assertEqual(peer["first"], T - 100 * D)
        self.assertEqual(peer["last"], T - 5 * H)
        self.assertEqual(peer["lastOut"], T - 3 * D)
        self.assertEqual(peer["lastIn"], T - 5 * H)
        self.assertIs(peer["lastFromSelf"], False)
        self.assertEqual(stats["nobody"]["n"], 0)
        everything = agentx_reads.stats(self.db, {})
        self.assertEqual(everything["data"]["wxid_peer"]["n"], 5)
        self.assertEqual(everything["data"]["123@chatroom"]["n"], 5)
        single = agentx_reads.stats(self.db, {"chatId": "wxid_done"})
        self.assertEqual((single["stats"]["n"], single["stats"]["lastFromSelf"]), (2, True))

    def test_people_decodes_labels_and_matches_pinyin(self):
        result = agentx_reads.people(self.db, {"q": "jrj"})
        self.assertEqual([item["username"] for item in result["data"]], ["wxid_peer"])
        person = result["data"][0]
        self.assertEqual(person["labels"], ["家人", "好友们"])
        self.assertEqual(person["labelIds"], [1, 3])
        self.assertTrue(person["pinned"] and person["isFriend"])
        self.assertEqual(person["profile"]["gender"], 2)
        self.assertEqual(person["stats"]["n"], 5)
        self.assertTrue(result["labelsDecoded"])
        self.assertNotIn("commonGroups", person)
        exact = agentx_reads.people(self.db, {"username": "wxid_peer"})
        self.assertEqual({g["chatId"] for g in exact["data"][0]["commonGroups"]},
                         {"123@chatroom", "456@chatroom"})
        broken = agentx_reads.people(self.db, {"q": "bad", "withStats": "0"})
        self.assertIsNone(broken["data"][0]["labels"])
        self.assertFalse(broken["labelsDecoded"])
        self.assertNotIn("stats", broken["data"][0])
        friends = agentx_reads.people(self.db, {"friendsOnly": "1", "limit": 50})
        self.assertNotIn("gh_news", [item["username"] for item in friends["data"]])
        self.assertNotIn("wxid_stranger", [item["username"] for item in friends["data"]])
        with self.assertRaises(ValueError):
            agentx_reads.people(self.db, {"username": "../x"})

    def test_pins_use_flag_0x800_and_sort_by_last_time(self):
        result = agentx_reads.pins(self.db, {})
        self.assertEqual([item["chatId"] for item in result["data"]], ["wxid_peer", "123@chatroom"])
        self.assertTrue(result["data"][1]["isGroup"] and result["data"][1]["muted"])
        self.assertEqual(result["data"][0]["stats"]["nSelf"], 2)

    def test_unreplied_private_and_group_mentions(self):
        result = agentx_reads.unreplied(self.db, {"minHours": 2, "maxDays": 7, "now": T})
        by_id = {item["chatId"]: item for item in result["data"]}
        self.assertEqual(set(by_id), {"wxid_peer", "123@chatroom"})
        peer = by_id["wxid_peer"]
        self.assertEqual((peer["lastInTime"], peer["lastOutTime"], peer["pendingCount"]),
                         (T - 5 * H, T - 3 * D, 2))
        self.assertEqual([m["text"] for m in peer["lastMessages"]][-2:], ["hello?", "are you there"])
        self.assertFalse(peer["lastMessages"][-1]["fromSelf"])
        group = by_id["123@chatroom"]
        self.assertTrue(group["mentionsMe"])
        self.assertEqual(group["pendingCount"], 2)
        self.assertEqual(group["mentionKinds"], ["quote", "text"])
        self.assertEqual(group["lastInTime"], T - 10 * H)
        self.assertEqual(group["mentions"][0]["senderName"], "家人甲")
        self.assertEqual([item["chatId"] for item in result["data"]], ["wxid_peer", "123@chatroom"])
        self.assertEqual(result["skipped"].get("replied"), 1)
        self.assertEqual(result["skipped"].get("never_replied_non_friend"), 1)
        self.assertEqual(result["skipped"].get("too_recent"), 1)
        self.assertEqual(result["skipped"].get("system_or_official"), 2)
        private_only = agentx_reads.unreplied(self.db, {"now": T, "includeGroups": "0"})
        self.assertEqual([item["chatId"] for item in private_only["data"]], ["wxid_peer"])
        with self.assertRaises(ValueError):
            agentx_reads.unreplied(self.db, {"minHours": 48, "maxDays": 1})

    def test_history_merges_shards_and_pages_backward_without_gaps(self):
        latest = bridge.history_page(self.db, {"chatId": "wxid_peer", "limit": 2})
        self.assertEqual([row["content"] for row in latest["data"]], ["pat", "are you there"])
        self.assertEqual(latest["data"][1]["sender_username"], "wxid_peer")
        self.assertEqual(latest["direction"], "latest")
        seen, before = [row["sort_seq"] for row in latest["data"]], latest["prevCursor"]
        for _ in range(10):
            page = bridge.history_page(self.db, {"chatId": "wxid_peer", "limit": 2, "beforeSeq": before})
            self.assertEqual(page["direction"], "backward")
            seen.extend(row["sort_seq"] for row in page["data"])
            if not page["hasMore"]:
                break
            before = page["prevCursor"]
        self.assertEqual(len(seen), 7)
        self.assertEqual(seen, sorted(seen, reverse=True))
        self.assertEqual(len(set(seen)), 7)
        forward, cursor = [], 0
        for _ in range(10):
            page = bridge.history_page(self.db, {"chatId": "wxid_peer", "limit": 3, "cursor": str(cursor)})
            forward.extend(row["sort_seq"] for row in page["data"])
            if not page["hasMore"]:
                break
            cursor = page["nextCursor"]
        self.assertEqual(forward, sorted(seen))
        old = bridge.history_page(self.db, {"chatId": "wxid_peer", "limit": 5, "beforeSeq": str((T - 50 * D) * 1000)})
        self.assertEqual([row["content"] for row in old["data"]], ["system", "old theirs", "old mine"])
        self.assertEqual([row["sender_username"] for row in old["data"]][1:], ["wxid_peer", "wxid_self"])
        self.assertFalse(old["hasMore"])
        with self.assertRaises(ValueError):
            bridge.history_page(self.db, {"chatId": "wxid_peer", "cursor": "1", "beforeSeq": "5"})

    def test_send_readback_follows_chat_into_newest_shard(self):
        user = "wxid_dormant"
        table = bridge._message_table_name(user)
        columns = ("local_id INTEGER, server_id INTEGER, local_type INTEGER, real_sender_id INTEGER, "
                   "create_time INTEGER, message_content BLOB, source BLOB, packed_info_data BLOB, "
                   "sort_seq INTEGER, status INTEGER, origin_source INTEGER")
        conn = sqlite3.connect(self.files["message\\message_1.db"])
        conn.execute(f'CREATE TABLE "{table}" ({columns})')
        conn.execute(f'INSERT INTO "{table}" VALUES(1,7,1,2,10,?,NULL,NULL,100,2,1)', (b"old",))
        conn.commit()
        conn.close()
        baseline, rel = bridge._latest_sort_sequence(self.db, user)
        self.assertEqual((baseline, rel), (100, "message\\message_1.db"))
        self.assertEqual(bridge._message_write_shard(self.db), "message\\message_0.db")
        self.assertEqual(bridge._send_readback_rows(self.db, user, baseline, rel)[0], [])
        conn = sqlite3.connect(self.files["message\\message_0.db"])
        conn.execute(f'CREATE TABLE "{table}" ({columns})')
        conn.execute(f'INSERT INTO "{table}" VALUES(1,9,1,6,20,?,NULL,NULL,200,2,1)', (b"sent now\n",))
        conn.commit()
        conn.close()
        rows, found = bridge._send_readback_rows(self.db, user, baseline, rel)
        self.assertEqual(([row["sort_seq"] for row in rows], found), ([200], "message\\message_0.db"))
        readback = bridge._verify_new_text(self.db, user, "sent now", baseline, rel, timeout=1)
        self.assertEqual((readback["sort_seq"], readback["server_id"]), (200, 9))
        self.assertEqual(bridge._latest_sort_sequence(self.db, user), (200, "message\\message_0.db"))

    def test_ui_write_prechecks_and_missing_module(self):
        state = bridge.agentx_ui_write(self.db, "agentx_pin", {"chatId": "wxid_peer", "pinned": True})
        self.assertEqual((state["changed"], state["verified"], state["dispatchAttempted"]), (False, True, False))
        conflict = bridge.agentx_ui_write(self.db, "agentx_remark", {
            "username": "wxid_peer", "remark": "new", "expectedRemark": "not current"})
        self.assertTrue(conflict["conflict"])
        self.assertEqual(conflict["before"]["remark"], "家人甲")
        same = bridge.agentx_ui_write(self.db, "agentx_remark", {"username": "wxid_peer", "remark": "家人甲"})
        self.assertFalse(same["changed"])
        fake_ui = types.SimpleNamespace(set_pin=mock.Mock(side_effect=ValueError("bad chat")))
        with mock.patch.object(bridge, "_agentx_module",
                               side_effect=lambda name: fake_ui if name == "agentx_ui" else agentx_reads):
            with self.assertRaises(bridge.SendOperationError) as caught:
                bridge.agentx_ui_write(self.db, "agentx_pin", {"chatId": "wxid_done", "pinned": True})
        self.assertEqual((caught.exception.stage, caught.exception.dispatch_attempted), ("validation", False))
        real_import = bridge._agentx_module

        def no_ui(name):
            if name == "agentx_ui":
                raise ModuleNotFoundError("No module named 'agentx_ui'")
            return real_import(name)

        with mock.patch.object(bridge, "_agentx_module", side_effect=no_ui):
            with self.assertRaises(bridge.SendOperationError) as caught:
                bridge.agentx_ui_write(self.db, "agentx_pin", {"chatId": "wxid_done", "pinned": True})
        self.assertEqual(caught.exception.stage, "agentx_ui_missing")
        self.assertFalse(caught.exception.dispatch_attempted)
        with self.assertRaises(bridge.SendOperationError) as caught:
            bridge.agentx_ui_write(self.db, "agentx_pin", {"chatId": "wxid_nobody", "pinned": True})
        self.assertEqual(caught.exception.stage, "target_lookup")

    def test_unchanged_decrypted_copy_is_reused_despite_100ns_mtime(self):
        try:
            from wechatauto import db as wechat_db
        except Exception as exc:  # pragma: no cover - library only on the gateway host
            self.skipTest(f"wechatauto unavailable: {exc}")
        base = pathlib.Path(self._tmp.name)
        src, workdir = base / "src" / "message_9.db", base / "work"
        src.parent.mkdir()
        workdir.mkdir()
        rel = os.path.join("message", "message_9.db")
        sqlite3.connect(src).close()
        src.write_bytes(b"\0" * 8192)
        os.utime(src, ns=(1_792_678_696_051_517_500, 1_792_678_696_051_517_500))
        dst = workdir / rel.replace(os.sep, "__")
        conn = sqlite3.connect(dst)
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.commit()
        conn.close()
        with open(dst, "ab") as handle:
            handle.write(b"\0" * max(0, 8192 - dst.stat().st_size))
        stamp = "%d,%f,%d,%f,%d,%d" % (wechat_db.STAMP_VERSION, os.path.getmtime(src), 8192, 0.0, 0, 0)
        (workdir / (dst.name + ".stamp")).write_text(stamp)
        self.assertNotEqual(float(stamp.split(",")[1]), os.path.getmtime(src))

        class LibDB:
            _keys = {rel: b"k" * 32}
            def _db_path(self, value):
                return str(src)
            def _wal_path(self, value):
                return None
        lib = LibDB()
        lib.workdir = str(workdir)
        opened = bridge._open_unchanged_copy(lib, rel)
        self.assertIsNotNone(opened)
        self.assertEqual(opened.execute("SELECT name FROM sqlite_master").fetchone()[0], "t")
        opened.close()
        src.write_bytes(b"\0" * 12288)
        self.assertIsNone(bridge._open_unchanged_copy(lib, rel))
        self.assertIsNone(bridge._open_unchanged_copy(lib, "message/other.db"))

    def test_bridge_lock_is_reentrant_within_one_process(self):
        with bridge.exclusive_bridge_lock(timeout=2):
            with bridge.exclusive_bridge_lock(timeout=0.1):
                pass
            self.assertEqual(bridge._BRIDGE_LOCK_DEPTH, 1)
        self.assertEqual(bridge._BRIDGE_LOCK_DEPTH, 0)

    def test_protobuf_label_decoder_rejects_non_id_lists(self):
        names = {1: "家人"}
        self.assertEqual(agentx_reads.decode_contact_extra(_pb_len(30, "1,9"), names)["labels"], ["家人"])
        self.assertIsNone(agentx_reads.decode_contact_extra(_pb_len(30, "abc"), names))
        self.assertIsNone(agentx_reads.decode_contact_extra(b"\x0a\x05ab", names))
        self.assertEqual(agentx_reads.decode_contact_extra(b"", names)["labels"], [])


class AgentxGateway20261027Tests(unittest.TestCase):
    FULL, READ = "f" * 40, "r" * 40

    def _serve(self, worker, *, write_ready=True):
        # wave 2: contact writes are rate limited (>= 8 s apart) by agentx_admin;
        # these tests issue several writes back to back.
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211,
                                      "agentxAdmin": {"contactMinIntervalSeconds": 0}})
        state.phase = "connected"
        state.account = "wxid_owner0000001"  # fix 2026-10-28: unknown owner now freezes writes
        state.allow_legacy_ui_writes = write_ready
        state._worker = worker
        server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        server.app = state
        server.api_key = self.FULL
        server.read_api_key = self.READ
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def _call(self, server, path, *, body=None, key=None, idem=None):
        headers = {"Authorization": "Bearer " + (key or self.FULL)}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
            if idem:
                headers["Idempotency-Key"] = idem
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", data=data,
                                         headers=headers, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(request, timeout=WAIT) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_read_routes_forward_validated_payloads(self):
        calls = []

        def worker(operation, payload=None, timeout=90):
            calls.append((operation, payload, timeout))
            return {"data": [], "count": 0}

        server = self._serve(worker)
        status, _ = self._call(server, "/v1/people?q=" + _quote("家人甲") + "&limit=5", key=self.READ)
        self.assertEqual(status, 200)
        self.assertEqual(calls[-1][:2], ("agentx_people", {
            "q": "家人甲", "username": None, "limit": 5, "friendsOnly": False, "withStats": True}))
        self.assertEqual(self._call(server, "/v1/pins", key=self.READ)[0], 200)
        self.assertEqual(calls[-1][0], "agentx_pins")
        self.assertEqual(self._call(server, "/v1/unreplied?minHours=2&maxDays=7&includeGroups=0", key=self.READ)[0], 200)
        self.assertEqual(calls[-1][1], {"minHours": 2.0, "maxDays": 7.0, "includeGroups": False, "limit": 100})
        self.assertEqual(self._call(server, "/v1/stats?chatId=wxid_friend000002", key=self.READ)[0], 200)
        self.assertEqual(calls[-1][:2], ("agentx_stats", {"chatId": "wxid_friend000002"}))
        self.assertEqual(self._call(server, "/v1/history?chatId=wxid_a&beforeSeq=123&limit=5", key=self.READ)[0], 200)
        self.assertEqual(calls[-1][1]["beforeSeq"], "123")
        count = len(calls)
        for bad in ("/v1/unreplied?minHours=abc", "/v1/unreplied?minHours=48&maxDays=1",
                    "/v1/people?username=../x", "/v1/stats?chatId=a%20b",
                    "/v1/history?chatId=wxid_a&beforeSeq=-1", "/v1/people?withStats=maybe"):
            self.assertEqual(self._call(server, bad, key=self.READ)[0], 400, bad)
        self.assertEqual(len(calls), count)

    def test_pin_ledger_replays_and_rejects_key_reuse(self):
        calls = []

        def worker(operation, payload=None, timeout=90):
            calls.append((operation, payload, timeout))
            return {"chatId": payload["chatId"], "requested": True, "before": False, "after": True,
                    "changed": True, "verified": True, "menuItem": "置顶"}

        server = self._serve(worker)
        key = "pin-" + uuid.uuid4().hex
        body = {"chatId": "wxid_friend000002", "pinned": True}
        self.assertEqual(self._call(server, "/v1/sessions/pin", body=body, key=self.READ, idem=key)[0], 403)
        self.assertEqual(self._call(server, "/v1/sessions/pin", body=body)[0], 400)
        self.assertEqual(self._call(server, "/v1/sessions/pin", body={"chatId": "x", "pinned": "yes"}, idem=key)[0], 400)
        status, first = self._call(server, "/v1/sessions/pin", body=body, idem=key)
        self.assertEqual((status, first["status"], first["replayed"], first["menuItem"]), (200, "verified", False, "置顶"))
        self.assertEqual(calls, [("agentx_pin", body, gateway.AGENTX_UI_TIMEOUT)])
        status, again = self._call(server, "/v1/sessions/pin", body=body, idem=key)
        self.assertEqual((status, again["replayed"], again["after"]), (200, True, True))
        self.assertEqual(len(calls), 1)
        status, clash = self._call(server, "/v1/sessions/pin", body={**body, "pinned": False}, idem=key)
        self.assertEqual((status, clash["status"]), (409, "key_conflict"))
        status, ledger = self._call(server, "/v1/ops?key=" + key, key=self.READ)
        self.assertEqual((status, ledger["status"], ledger["operation"], ledger["target"]),
                         (200, "verified", "pin", "wxid_friend000002"))
        self.assertEqual(self._call(server, "/v1/ops?key=missing-" + uuid.uuid4().hex, key=self.READ)[0], 404)
        self.assertEqual(len(calls), 1)

    def test_remark_conflict_retryable_failure_and_gate(self):
        outcomes = []

        def worker(operation, payload=None, timeout=90):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        server = self._serve(worker)
        body = {"username": "wxid_x", "remark": "张三 同事", "expectedRemark": "旧"}
        outcomes.append({"username": "wxid_x", "conflict": True, "verified": False, "dispatchAttempted": False})
        status, result = self._call(server, "/v1/contacts/remark", body=body, idem="remark-" + uuid.uuid4().hex)
        self.assertEqual((status, result["status"]), (409, "conflict"))
        key = "remark-" + uuid.uuid4().hex
        outcomes.append(gateway.BridgeWorkerError(
            "agentx_ui is not available", details={"stage": "agentx_ui_missing", "dispatchAttempted": False}))
        status, result = self._call(server, "/v1/contacts/remark", body=body, idem=key)
        self.assertEqual((status, result["status"], result["stage"]), (503, "failed_retryable", "agentx_ui_missing"))
        outcomes.append({"username": "wxid_x", "verified": True, "changed": True,
                         "before": {"remark": "旧"}, "after": {"remark": "张三 同事"}})
        status, result = self._call(server, "/v1/contacts/remark", body=body, idem=key)
        self.assertEqual((status, result["status"], result["attemptCount"]), (200, "verified", 2))
        self.assertEqual(self._call(server, "/v1/contacts/remark",
                                    body={"username": "wxid_x", "remark": "a\nb"}, idem=key + "x")[0], 400)
        outcomes.append(gateway.BridgeWorkerError(
            "rejected before any UI action: only saved friends",
            details={"stage": "validation", "dispatchAttempted": False}))
        status, result = self._call(server, "/v1/contacts/remark", idem=key + "z",
                                    body={"username": "wxid_y", "remark": "x", "description": "two\nlines",
                                          "allowMarkRead": True})
        self.assertEqual((status, result["status"]), (422, "rejected"))
        self.assertEqual(self._call(server, "/v1/contacts/remark", idem=key + "w",
                                    body={"username": "wxid_y", "remark": "x", "allowMarkRead": "yes"})[0], 400)
        self.assertEqual(self._call(server, "/v1/contacts/remark",
                                    body={"username": "1@chatroom", "remark": "a"}, idem=key + "y")[0], 400)
        gated = self._serve(lambda *a, **k: self.fail("worker must not run"), write_ready=False)
        status, result = self._call(gated, "/v1/sessions/pin", body={"chatId": "wxid_x", "pinned": False},
                                    idem="gate-" + uuid.uuid4().hex)
        self.assertEqual((status, result["status"], result["stage"]), (503, "failed_retryable", "backend_gate"))

    def test_capabilities_and_status_list_agentx(self):
        state = gateway.GatewayState({"bind": "127.0.0.1", "port": 3211})
        state.phase = "profile_cached"
        capabilities = state.capabilities()
        for name in ("people", "pins", "unreplied", "stats", "historyBeforeSeq"):
            self.assertTrue(capabilities["read"][name], name)
        self.assertFalse(capabilities["write"]["pin"])
        self.assertIn("remark", capabilities["write"])
        self.assertIn("agentxUiInProgress", state.status())
        self.assertIn("agentxOps", state.status()["archive"])


class SendNavigationLeftovers20261028Tests(unittest.TestCase):
    """Search fallback with the 公众号 feed (or another tab) left in the main window."""

    # The name goes into the toolbar's search box only (never the feed's), and that box is
    # emptied once the result was clicked: left filled, its overlay keeps covering the opened
    # chat and the title check fails (2026-12-01).
    SEARCHED_THEN_CLEARED = [("toolbar", "Alpha", "before result"), ("toolbar", "", "after result")]

    class Rect:
        def __init__(self, left, top, right, bottom):
            self.left, self.top, self.right, self.bottom = left, top, right, bottom

    class Ctl:
        def __init__(self, ctype, name="", rect=(0, 0, 0, 0), cls="", aid="", children=()):
            self.ControlTypeName, self.Name, self.ClassName, self.AutomationId = ctype, name, cls, aid
            self.BoundingRectangle = SendNavigationLeftovers20261028Tests.Rect(*rect)
            self.NativeWindowHandle = 0
            self.children = list(children)
            self.parent = None
            for child in self.children:
                child.parent = self

        def GetChildren(self):
            return list(self.children)

        def GetParentControl(self):
            return self.parent

    def build(self, *, tab="chat", toolbar=1, invoke_works=True, right_edit=False, legacy="feed"):
        Ctl = self.Ctl
        state = {"tab": tab, "search_open": False, "chat": "Somebody Else", "events": [],
                 "edits": []}
        test = self
        feed_button = Ctl("ButtonControl", "搜索", (932, 82, 988, 138), "mmui::XButton", "notify_button_x")
        deep = feed_button
        for level in range(20):  # the feed button sits ~22 levels deep, out of _control_hwnd's reach
            deep = Ctl("GroupControl", "", (456, 160, 1196, 1430), "mmui::XView", children=[deep])
        right_pane = Ctl("CustomControl", "", (456, 64, 1196, 1430), "mmui::XStackedWidget", children=[deep])
        toolbar_buttons = [Ctl("ButtonControl", "搜索", (304 - 60 * i, 84, 360 - 60 * i, 140), "mmui::XButton")
                           for i in range(toolbar)]
        header = Ctl("GroupControl", "", (158, 84, 360, 140), "mmui::XHBoxView", children=toolbar_buttons)
        cells = [Ctl("ListItemControl", "Chat %d\n12:00" % i, (134, 160 + 130 * i, 456, 290 + 130 * i),
                     "mmui::ChatSessionCell", "session_item_%d" % i) for i in range(3)]
        list_node = Ctl("ListControl", "会话", (134, 160, 456, 1430), "mmui::XTableView", "session_list",
                        children=cells)
        left = Ctl("GroupControl", "", (134, 64, 456, 1430), "mmui::XView", children=[header, list_node])

        class Found:
            def __init__(self, control):
                self.__dict__.update(control.__dict__)
                self.control = control

            def Exists(self, *args):
                return True

            def GetParentControl(self):
                return self.control.parent

        legacy_first = (Found(feed_button) if legacy == "feed"
                        else Found(toolbar_buttons[0]) if legacy == "toolbar" and toolbar_buttons else None)

        class Tab(Ctl):
            def GetInvokePattern(self):
                class Pattern:
                    def Invoke(self_inner):
                        state["events"].append("invoke-tab")
                        if invoke_works:
                            state["tab"] = "chat"
                return Pattern()

        nav = Tab("ButtonControl", "微信", (14, 188, 134, 260), "mmui::XTabBarItem")
        nav_bar = Ctl("ToolBarControl", "导航", (14, 0, 134, 1438), "mmui::MainTabBar", children=[nav])

        class SessionList:
            BoundingRectangle = list_node.BoundingRectangle

            def Exists(self, *args):
                return state["tab"] == "chat"

            def GetChildren(self):
                return list_node.GetChildren() if state["tab"] == "chat" else []

        class Edit:
            def __init__(self, which, rect):
                self.which = which
                self.BoundingRectangle = test.Rect(*rect)

            def GetValuePattern(self):
                return self

            def SetValue(self, value):
                state["edits"].append((self.which, value, "after result" if "result-click" in state["events"]
                                       else "before result"))

        left_edit = Edit("toolbar", (158, 84, 360, 140))
        feed_edit = Edit("feed", (600, 82, 900, 138))

        class Absent:
            def Exists(self, *args):
                return False

        class Window(Ctl):
            def ListControl(self, **kwargs):
                assert kwargs == {"AutomationId": "session_list"}
                return SessionList()

            def ButtonControl(self, **kwargs):
                if kwargs.get("ClassName") == "mmui::XTabBarItem" and kwargs.get("Name") == "微信":
                    class Found:
                        def Exists(self_inner, *args):
                            return True
                    found = Found()
                    found.__class__ = type("FoundTab", (Tab,), {"Exists": lambda self_inner, *a: True})
                    found.__dict__.update(nav.__dict__)
                    return found
                state["events"].append(("legacy-button", kwargs))
                # UIA's first match in tree order: the right pane comes first
                return legacy_first if legacy_first is not None else Absent()

            def EditControl(self, **kwargs):
                return Absent()

        window = Window("WindowControl", "微信", (1, 0, 1217, 1451), "mmui::MainWindow",
                        children=[right_pane, left, nav_bar])
        window.NativeWindowHandle = 555

        class Input:
            @property
            def Name(self):
                return state["chat"]

        class Driver:
            def _chat_input(self, win):
                return Input()

            def _search_box(self, win):
                if state["search_open"]:
                    return left_edit
                return feed_edit if right_edit else None

        item = object()

        def window_click(hwnd, control):
            state["events"].append(("window-click", hwnd, control.Name, control.BoundingRectangle.left))
            if getattr(control, "control", control) in toolbar_buttons:
                state["search_open"] = True

        def control_click(control):
            if control is item:
                state["events"].append("result-click")
                state["chat"] = "Alpha"
            else:
                state["events"].append(("control-click", getattr(control, "Name", None)))
                if getattr(control, "Name", None) == "微信":
                    state["tab"] = "chat"

        auto = types.ModuleType("uiautomation")
        auto.EditControl = lambda **kwargs: Absent()
        patches = [
            mock.patch.dict(sys.modules, {"uiautomation": auto}),
            mock.patch.object(bridge, "_post_window_click", side_effect=window_click),
            mock.patch.object(bridge, "_post_control_click", side_effect=control_click),
            mock.patch.object(bridge, "_find_exact_search_item", return_value=item),
            mock.patch.object(bridge, "_post_search_shortcut",
                              side_effect=lambda hwnd, vk: state["events"].append(("keys", vk))),
            mock.patch.object(bridge.time, "sleep", return_value=None),
        ]
        return Driver(), window, state, patches, feed_button, toolbar_buttons

    def open(self, driver, window, patches, target=None):
        with ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            return bridge._open_chat_window_message(
                driver, window, target or {"query": "Alpha", "expectedName": "Alpha"})

    def test_feed_pane_search_uses_the_toolbar_button_left_of_the_session_list(self):
        driver, window, state, patches, feed, toolbar = self.build()
        self.assertTrue(self.open(driver, window, patches))
        self.assertEqual(state["events"], [("window-click", 555, "搜索", 304), "result-click"])
        self.assertEqual(state["edits"], self.SEARCHED_THEN_CLEARED)
        self.assertEqual(state["chat"], "Alpha")

    def test_other_tab_returns_to_the_chat_list_by_invoke_before_searching(self):
        driver, window, state, patches, feed, toolbar = self.build(tab="contacts")
        self.assertTrue(self.open(driver, window, patches))
        self.assertEqual(state["events"][0], "invoke-tab")
        self.assertNotIn(("control-click", "微信"), state["events"])
        self.assertEqual(state["events"][1:], [("window-click", 555, "搜索", 304), "result-click"])
        self.assertFalse([e for e in state["events"] if isinstance(e, tuple) and e[0] == "keys"])

    def test_invoke_without_effect_falls_back_to_a_tab_click(self):
        driver, window, state, patches, feed, toolbar = self.build(tab="contacts", invoke_works=False)
        self.assertTrue(self.open(driver, window, patches))
        self.assertEqual(state["events"][:3],
                         ["invoke-tab", ("control-click", "微信"), ("window-click", 555, "搜索", 304)])

    def test_right_pane_search_controls_are_never_used(self):
        driver, window, state, patches, feed, toolbar = self.build(toolbar=0, right_edit=True)
        with self.assertRaises(RuntimeError) as raised:
            self.open(driver, window, patches)
        self.assertEqual(str(raised.exception), "Weixin search control is unavailable")
        # the old first-match lookup is asked, but its right-pane answer is refused
        self.assertIn(("legacy-button", {"Name": "搜索"}), state["events"])
        self.assertFalse([e for e in state["events"] if isinstance(e, tuple) and e[0] == "window-click"])
        self.assertEqual(state["edits"], [])

    def test_legacy_lookup_still_used_when_it_finds_the_toolbar_button(self):
        driver, window, state, patches, feed, toolbar = self.build(toolbar=2, legacy="toolbar")
        self.assertTrue(self.open(driver, window, patches))  # walk is ambiguous, old lookup is not
        self.assertEqual(state["events"], [("legacy-button", {"Name": "搜索"}),
                                           ("window-click", 555, "搜索", 304), "result-click"])

    def test_feed_edit_ignored_then_toolbar_opens_the_real_editor(self):
        driver, window, state, patches, feed, toolbar = self.build(right_edit=True)
        self.assertTrue(self.open(driver, window, patches))
        self.assertEqual(state["events"], [("window-click", 555, "搜索", 304), "result-click"])
        self.assertEqual(state["edits"], self.SEARCHED_THEN_CLEARED)

    def test_search_button_must_be_unique_left_of_the_list(self):
        driver, window, state, patches, feed, toolbar = self.build(toolbar=2)
        session_list = window.ListControl(AutomationId="session_list")
        self.assertIsNone(bridge._chat_search_button(window, session_list))
        driver, window, state, patches, feed, toolbar = self.build(toolbar=1)
        session_list = window.ListControl(AutomationId="session_list")
        self.assertIs(bridge._chat_search_button(window, session_list), toolbar[0])
        self.assertIsNone(bridge._chat_search_button(window, None))
        with self.assertRaises(RuntimeError):
            bridge._control_hwnd(feed)  # why the old name lookup failed

    def test_chat_list_detection(self):
        Ctl = self.Ctl
        chat = Ctl("ListControl", children=[Ctl("ListItemControl", cls="mmui::ChatStickyFoldCell")])
        other = Ctl("ListControl", children=[Ctl("ListItemControl", cls="mmui::ContactsCellView")])
        self.assertTrue(bridge._is_chat_session_list(chat))
        self.assertTrue(bridge._is_chat_session_list(Ctl("ListControl")))
        self.assertFalse(bridge._is_chat_session_list(other))
