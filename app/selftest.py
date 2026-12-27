#!/usr/bin/env python3
"""Post-update self-test for the WeChat gateway (P7, 2026-11-09).

Runs under the gateway .venv python in the interactive session, started by the
Windows scheduled task ``WeChat-Gateway-SelfTest`` every 15 minutes and at logon.

Each run is a CHEAP check (lock-free ``probe`` + Weixin.exe FileVersion).  A FULL
run happens only when

* the Weixin build differs from the build of the last full run (``build_change``),
* the last full run is older than the latest 04:30 Europe/London (``daily``), or
* ``--force`` is given (``manual``).

A full run re-proves every gateway feature: read ops and ``key_selfcheck`` via
``bridge_worker.py`` (one short-lived worker process per operation, so the
cross-process bridge lock is held only per operation), UI preflights that never
change anything (``probe``, ``send_text_preflight``, ``send_file_dry_run``,
``agentx_preflight`` for each op, optional group/@/create-group preflights on
targets from ``state/selftest-config.json``), and exactly two real writes, both
to the owner's own ``filehelper``:

1. text ``selftest <build> <iso> <nonce>`` through the gateway HTTP API
   (``POST /v1/messages/text`` with the full key, Idempotency-Key and
   X-Text-SHA256, then ``GET /v1/outbound``);
2. a file round trip through bridge op ``send_file`` with ``selfTest=true`` on a
   file staged under ``native-files/uploads/selftest/<uuid>/``, verified by the
   server-confirmed readback (status 2 + serverId).

Results go to ``state/selftest.json`` (contract schema 1).  A build whose file
round trip passed is added to ``native-files/state/uia-verified-builds.json``
(images false).  Both writes are skipped (status ``skip``) while
``allowLegacyUiWrites`` in ``config.json`` is ``false`` or
``state/WRITES_PAUSED`` exists.
A one-line summary is pushed to filehelper only when ``overall`` or the build
changed compared with what was last pushed (``lastPushed``), and never after an
unsafe UI state, without a confirmed owner account or without an attached UI.
Nothing is ever sent to anyone other than ``filehelper``.

Review fixes (2026-11-09): worker deaths during UI preflights count as unsafe;
P8's send_at ``requires_typing`` result is a pass; a 22-min run budget
(RUN_BUDGET); writes are recorded in selftest-attempt.json before dispatch and
never repeated by a retry the same day; skipped writes on a not-yet-allowlisted
build are retried once writes resume; ``weixinBuild`` is P1's dll-folder build,
``exeFileVersion`` the allowlist key.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

RUNTIME_HOME = Path(os.environ.get("WECHAT_GATEWAY_HOME", Path(__file__).resolve().parent.parent)).resolve()
APP_DIR = Path(__file__).resolve().parent
WORKER_PATH = APP_DIR / "bridge_worker.py"
RESULT_PREFIX = "__WECHAT_GATEWAY_RESULT__="
STATE_DIR = RUNTIME_HOME / "state"
SELFTEST_PATH = STATE_DIR / "selftest.json"
LAST_CHECK_PATH = STATE_DIR / "selftest-last-check.json"
ATTEMPT_PATH = STATE_DIR / "selftest-attempt.json"
CONFIG_PATH = STATE_DIR / "selftest-config.json"
RUN_LOCK_PATH = STATE_DIR / "selftest.lock"
LOG_PATH = STATE_DIR / "selftest.log"
BUILD_STATE_PATH = STATE_DIR / "weixin-build.json"
WRITES_PAUSED_PATH = STATE_DIR / "WRITES_PAUSED"
API_KEY_PATH = RUNTIME_HOME / "api-key.txt"
GATEWAY_CONFIG_PATH = RUNTIME_HOME / "config.json"
UPLOAD_ROOT = RUNTIME_HOME / "native-files" / "uploads"
SELFTEST_UPLOAD_DIR = UPLOAD_ROOT / "selftest"
ALLOWLIST_PATH = RUNTIME_HOME / "native-files" / "state" / "uia-verified-builds.json"
# Same default as bridge_worker.FILE_UIA_DEFAULT_BUILDS: when the allowlist file
# does not exist the worker trusts this set, so a new file must keep it.
ALLOWLIST_DEFAULT = {"4.2.0.9": {"images": False, "source": "probe 2026-11-08"}}
GATEWAY_URL = "http://127.0.0.1:3211"
OWNER_WXID = "wxid_owner0000001"
FILEHELPER = "filehelper"
STICKY_FOLD_MARKER_PATH = RUNTIME_HOME / "state" / "sticky-fold-expanded.json"
RETURN_RETRY_PAUSE_S = 20
TARGET_ID_RE = re.compile(r"[A-Za-z0-9_@.\-]{3,80}")
SCHEMA = 1
DAILY_AT = (4, 30)  # Europe/London
# A full run that started but never wrote selftest.json (crash, reboot, kill)
# is not retried automatically for this long, so a crashing run cannot write
# to filehelper every 15 minutes.
ATTEMPT_BACKOFF = timedelta(minutes=90)
# Review fix 2026-11-09: a full run never STARTS an operation that could still
# be running after RUN_BUDGET (operation timeout + LOCK_RETRY_SLACK must fit),
# so the run (plus the bounded summary push) ends well inside the scheduled
# task's ExecutionTimeLimit and no worker is ever killed mid-UI-action.
RUN_BUDGET = timedelta(minutes=22)
LOCK_RETRY_SLACK = 40.0  # bridge_lock wait (15 s) + 20 s pause before the one retry
TEXT_WRITE_BUDGET = 260.0  # POST 60 s + /v1/outbound polling 150 s + last poll 20 s + slack
FILE_WRITE_BUDGET = 180.0 + 90.0 + 2 * LOCK_RETRY_SLACK  # send_file + one late readback
DEADLINE_MARK = "run deadline reached"
# Failure stages of a bridge result that prove no UI was touched.
UNTOUCHED_STAGES = frozenset({"bridge_lock", "validation", "worker_start", "not_available", "run_deadline"})
# Kinds of skipped writes that are retried (same build, not yet allowlisted)
# as soon as writes are possible again.
RETRY_WRITE_KINDS = frozenset({"paused", "no_writes", "switch_off"})
KEY_RE = re.compile(r"[A-Za-z0-9._:-]{16,200}")
BUILD_RE = re.compile(r"\d+(?:\.\d+){3}")

FEATURES = (
    "reads.contacts", "reads.history", "reads.search", "reads.media", "reads.attachments",
    "reads.events", "db.keys", "ui.attach", "ui.navigate", "send.text", "send.file",
    "send.group_preflight", "pin", "mute", "remark", "labels", "phone", "create_label",
    "send_at", "official_star", "create_group",
)
# A failure of any of these makes the whole run "fail"; any other failure is
# "degraded".  Skips never count.
CRITICAL_FEATURES = frozenset({"reads.contacts", "reads.history", "db.keys", "ui.attach", "send.text"})
# agentx_preflight op -> feature key, and the safe target for each.  "filehelper"
# for pin/mute; None ("locate entry points only", P8) for the profile/label ops.
AGENTX_PREFLIGHT_TARGETS = (
    ("pin", "pin", FILEHELPER),
    ("mute", "mute", FILEHELPER),
    ("remark", "remark", None),
    ("labels", "labels", None),
    ("phone", "phone", None),
    ("create_label", "create_label", None),
    ("official_star", "official_star", None),
)
DEFAULT_CONFIG = {
    # Optional safe targets; null => the feature is reported as "skip".
    "safeTargets": {
        # Each value may be one id or a list of ids, tried in order: a
        # candidate refused before any UI step (unread messages, not in the
        # session list, ...) is skipped and the next one is tried.
        "group_text": None,           # chatroom id(s) for send_text_preflight (group)
        "send_at": None,              # chatroom id(s) for agentx_preflight op=send_at
        "create_group_member": None,  # wxid(s) for create_group_preflight
        "profile_friend": None,       # friend wxid(s): full-dialog remark/labels/phone/create_label
    },
    "pushSummary": True,
    "pushSummaryWhenPaused": False,
    # Real-person targets (profile_friend, groups) are used only when the
    # owner has not touched keyboard/mouse in this session for this long.
    "ownerIdleSeconds": 300,
    "gatewayUrl": GATEWAY_URL,
    "ownerWxid": OWNER_WXID,
}

LOG = logging.getLogger("wechat-selftest")


# --------------------------------------------------------------------------
# time helpers
# --------------------------------------------------------------------------

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _last_sunday(year: int, month: int) -> int:
    last = (datetime(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1))
    return last.day - ((last.weekday() + 1) % 7)


def _uk_offset_rule(dt_utc: datetime) -> timedelta:
    """UK civil offset (BST from 01:00 UTC on the last Sunday of March until
    01:00 UTC on the last Sunday of October)."""
    year = dt_utc.year
    start = datetime(year, 3, _last_sunday(year, 3), 1, tzinfo=timezone.utc)
    end = datetime(year, 10, _last_sunday(year, 10), 1, tzinfo=timezone.utc)
    return timedelta(hours=1) if start <= dt_utc < end else timedelta(0)


def london_offset(dt_utc: datetime) -> timedelta:
    try:
        from zoneinfo import ZoneInfo

        offset = dt_utc.astimezone(ZoneInfo("Europe/London")).utcoffset()
        if offset is not None:
            return offset
    except Exception:  # tzdata missing on Windows: fall back to the EU rule
        pass
    return _uk_offset_rule(dt_utc)


def daily_boundary(now_utc: datetime, at: tuple[int, int] = DAILY_AT) -> datetime:
    """The latest ``at`` (London wall clock) that is <= now, as a UTC datetime."""
    local = now_utc + london_offset(now_utc)
    day = local.date()
    for _ in range(3):
        wall = datetime(day.year, day.month, day.day, at[0], at[1], tzinfo=timezone.utc)
        # Convert the London wall time back to UTC using the offset in force then.
        candidate = wall - london_offset(wall - timedelta(hours=1))
        if candidate <= now_utc:
            return candidate
        day = day - timedelta(days=1)
    return now_utc - timedelta(days=1)


# --------------------------------------------------------------------------
# decision logic (pure, unit tested)
# --------------------------------------------------------------------------

def tested_exe_build(last: dict | None) -> str:
    """The Weixin.exe FileVersion a previous selftest.json was run on.

    ``weixinBuild`` is P1's build (weixin.dll folder name); ``exeFileVersion``
    (added 2026-11-09) is what read_weixin_build returns.  Older files only
    have ``weixinBuild``, which was the exe version then.
    """
    if not isinstance(last, dict):
        return ""
    return str(last.get("exeFileVersion") or last.get("weixinBuild") or "")


def decide_full(now_utc: datetime, build: str | None, last: dict | None, force: bool = False,
                attempt: dict | None = None, *, writes_possible: bool = False,
                allowlisted: bool | None = None):
    """Return (run_full, trigger, reason).

    ``build`` is the Weixin.exe FileVersion.  ``last`` is the previous
    state/selftest.json (or None).  A run that never finished (no finishedAt)
    does not count as the last full run of the day.  ``attempt`` is
    state/selftest-attempt.json: an unfinished attempt for the same build
    younger than ATTEMPT_BACKOFF suppresses automatic triggers.

    When the last run of this build skipped its writes only because they were
    paused or disabled (``writesSkipped.kind`` in RETRY_WRITE_KINDS), writes
    are possible again and the build is not allowlisted yet, the run is due
    again (trigger ``build_change``) instead of waiting for the next 04:30.
    """
    if force:
        return True, "manual", "--force"
    if not build:
        return False, None, "weixin build unknown (Weixin not running?)"
    if not isinstance(last, dict) or last.get("schema") != SCHEMA:
        run, trigger, reason = True, "build_change", "no previous self-test"
    elif tested_exe_build(last) != build:
        run, trigger, reason = True, "build_change", f"build {tested_exe_build(last)} -> {build}"
    else:
        finished = parse_iso(last.get("finishedAt"))
        boundary = daily_boundary(now_utc)
        skipped = last.get("writesSkipped") if isinstance(last.get("writesSkipped"), dict) else {}
        if finished is None or finished < boundary:
            run, trigger, reason = True, "daily", f"last full run before {iso(boundary)}"
        elif writes_possible and allowlisted is False and skipped.get("kind") in RETRY_WRITE_KINDS:
            run, trigger, reason = True, "build_change", (
                f"writes were skipped ({skipped.get('kind')}) on {build}, which is not allowlisted yet; "
                "retrying with writes")
        else:
            return False, None, f"build {build} already tested at {iso(finished)}"
    if isinstance(attempt, dict) and attempt.get("weixinBuild") == build:
        began = parse_iso(attempt.get("startedAt"))
        finished = parse_iso((last or {}).get("finishedAt")) if isinstance(last, dict) else None
        unfinished = began is not None and (finished is None or finished < began)
        if unfinished and now_utc - began < ATTEMPT_BACKOFF:
            return False, None, f"unfinished attempt at {iso(began)}; backing off ({reason})"
    return run, trigger, reason


def carried_writes(attempt: dict | None, last: dict | None, build: str | None, now_utc: datetime,
                   force: bool = False) -> dict:
    """Writes ({"text"|"file": iso}) already dispatched by an UNFINISHED attempt
    for the same build since the latest 04:30 London; a retry skips them so a
    killed run never resends.  ``--force`` (owner at the console) starts clean."""
    if force or not isinstance(attempt, dict) or attempt.get("weixinBuild") != build:
        return {}
    began = parse_iso(attempt.get("startedAt"))
    if began is None or began < daily_boundary(now_utc):
        return {}
    finished = parse_iso((last or {}).get("finishedAt")) if isinstance(last, dict) else None
    if finished is not None and finished >= began:
        return {}
    writes = attempt.get("writes") if isinstance(attempt.get("writes"), dict) else {}
    return {k: str(v) for k, v in writes.items() if k in ("text", "file") and v}


def ui_ready(probe: dict | None) -> tuple[bool, str]:
    session = (probe or {}).get("nativeSession") or {}
    if not (probe or {}).get("processRunning"):
        return False, "Weixin is not running"
    if session.get("state") != "chat_ui":
        return False, f"native session state {session.get('state')!r}"
    if session.get("detectionBackend") != "uia":
        return False, f"detection backend {session.get('detectionBackend')!r} (not uia)"
    return True, "chat_ui via uia"


def aggregate_overall(features: dict, unsafe_ui: str | None = None) -> str:
    """``unsafe_ui``: the step that may have left the Weixin UI changed; the
    rest of the UI work was aborted, so the run is a ``fail``."""
    if unsafe_ui:
        return "fail"
    statuses = {k: (v or {}).get("status") for k, v in features.items()}
    if not any(s == "pass" for s in statuses.values()):
        return "fail"
    failed = {k for k, s in statuses.items() if s == "fail"}
    if failed & CRITICAL_FEATURES:
        return "fail"
    if failed:
        return "degraded"
    return "pass"


def push_baseline(previous: dict | None) -> dict | None:
    """What the owner was last told: ``previous.lastPushed`` (carried forward
    across runs whose summary was not pushed).  A selftest.json written before
    lastPushed existed counts as pushed.  None = never pushed."""
    if not isinstance(previous, dict):
        return None
    if "lastPushed" in previous:
        last = previous.get("lastPushed")
        return last if isinstance(last, dict) else None
    return {"overall": previous.get("overall"), "weixinBuild": previous.get("weixinBuild")}


def should_push_summary(baseline: dict | None, current: dict) -> bool:
    """``baseline`` is push_baseline(previous selftest.json)."""
    if current.get("markedRead") or current.get("pendingMarkedRead") or current.get("stickyFoldMarker"):
        return True  # the owner must hear about these
    if not isinstance(baseline, dict):
        return True
    return (baseline.get("overall") != current.get("overall")
            or baseline.get("weixinBuild") != current.get("weixinBuild"))


def summary_line(current: dict, previous: dict | None) -> str:
    features = current.get("features") or {}
    failed = sorted(k for k, v in features.items() if (v or {}).get("status") == "fail")
    skipped = sorted(k for k, v in features.items() if (v or {}).get("status") == "skip")
    was = (previous or {}).get("overall")
    prev_build = (previous or {}).get("weixinBuild")
    parts = [f"[selftest] Weixin {current.get('weixinBuild')}"]
    if prev_build and prev_build != current.get("weixinBuild"):
        parts[0] += f" (was {prev_build})"
    parts.append(f"overall={current.get('overall')}" + (f" (was {was})" if was and was != current.get("overall") else ""))
    parts.append("failed: " + (",".join(failed) if failed else "-"))
    if skipped:
        parts.append("skipped: " + ",".join(skipped))
    if current.get("stickyFoldMarker"):
        parts.append("NOTE the pinned chat list may have been left expanded by an interrupted send; "
                     "check Weixin and fold it if needed")
    marked = current.get("pendingMarkedRead") or current.get("markedRead") or []
    if marked:
        parts.append("NOTE new messages arrived while a test opened these chats and are now read: "
                     + ", ".join(f"{m.get('chat')}x{m.get('count')}" + ("(unverified)" if m.get("unverified") else "")
                                 for m in marked if isinstance(m, dict)))
    parts.append(f"trigger={current.get('trigger')} {current.get('finishedAt')}")
    return " | ".join(parts)[:900]


def load_allowlist(path: Path | None = None):
    """Return (data, error).  Missing file => worker default; corrupt => error."""
    path = path or ALLOWLIST_PATH
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"builds": json.loads(json.dumps(ALLOWLIST_DEFAULT))}, None
    except OSError as exc:
        return None, f"cannot read allowlist: {type(exc).__name__}"
    try:
        data = json.loads(raw)
    except ValueError:
        return None, "allowlist is not valid JSON; left untouched"
    if not isinstance(data, dict) or not isinstance(data.get("builds"), dict):
        return None, "allowlist has no 'builds' object; left untouched"
    return data, None


def update_allowlist(build: str, evidence: dict, now_utc: datetime, path: Path | None = None):
    """Add ``build`` (images false) after a passed filehelper file round trip.

    Existing entries are never changed (an existing ``images: true`` stays).
    Returns (changed, detail).
    """
    if not build or not BUILD_RE.fullmatch(build):
        return False, f"refusing to allowlist malformed build {build!r}"
    path = path or ALLOWLIST_PATH
    data, error = load_allowlist(path)
    if error:
        return False, error
    if build in data["builds"]:
        return False, f"build {build} already allowlisted"
    entry = {"images": False, "source": f"selftest {iso(now_utc)}", "verifiedAt": iso(now_utc)}
    for key in ("serverId", "fileName", "md5"):
        if evidence.get(key):
            entry[key] = str(evidence[key])[:120]
    data["builds"][build] = entry
    atomic_write_json(path, data)
    return True, f"build {build} added to uia-verified-builds.json"


def writes_paused() -> str | None:
    if not WRITES_PAUSED_PATH.exists():
        return None
    reason = "flag file present"
    try:
        data = json.loads(WRITES_PAUSED_PATH.read_text(encoding="utf-8").strip() or "{}")
        if isinstance(data, dict) and data.get("reason"):
            reason = str(data["reason"])[:200]
    except Exception:
        pass
    return "writes paused: " + reason


def ui_writes_off() -> str | None:
    """Why the master write switch forbids the two writes, or None when it is on.

    The file round trip calls the bridge directly, so the gateway cannot refuse
    it.  Same rule as gateway.py: on unless config.json says JSON false.
    """
    if not GATEWAY_CONFIG_PATH.exists():
        return None  # writes are on by default
    config = read_json(GATEWAY_CONFIG_PATH)
    if not isinstance(config, dict):
        return "UI writes are off (config.json cannot be read; allowLegacyUiWrites unknown)"
    value = config.get("allowLegacyUiWrites", True)
    if value is True:
        return None
    if value is False:
        return "UI writes are off (allowLegacyUiWrites is false in config.json)"
    return "UI writes are off (allowLegacyUiWrites in config.json is not a JSON boolean)"


# --------------------------------------------------------------------------
# small IO helpers
# --------------------------------------------------------------------------

def atomic_write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_config(path: Path | None = None) -> dict:
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    data = read_json(path or CONFIG_PATH)
    if isinstance(data, dict):
        for key, value in data.items():
            if key == "safeTargets" and isinstance(value, dict):
                config["safeTargets"].update({k: v for k, v in value.items() if k in config["safeTargets"]})
            elif key in config:
                config[key] = value
    # Never let this file redirect the HTTP client off the loopback gateway or
    # swap the owner identity used as the write gate: that is the gateway's own
    # ownerWxid (config.json).
    if not str(config.get("gatewayUrl") or "").startswith("http://127.0.0.1:"):
        config["gatewayUrl"] = GATEWAY_URL
    config["ownerWxid"] = gateway_owner_wxid()
    return config


def gateway_owner_wxid() -> str:
    """``ownerWxid`` as agentx_admin reads it: top level first, then ``agentxAdmin``."""
    config = read_json(GATEWAY_CONFIG_PATH)
    config = config if isinstance(config, dict) else {}
    admin = config.get("agentxAdmin")
    admin = admin if isinstance(admin, dict) else {}
    # Left empty, the gateway treats the logged-in account as the owner.
    return str(config.get("ownerWxid") or admin.get("ownerWxid") or "")


def read_weixin_build() -> str | None:
    """Weixin.exe FileVersion (same method as bridge_worker.weixin_build, and
    the key of uia-verified-builds.json); falls back to the ``exeFileVersion``
    (else ``build``) of P1's state/weixin-build.json."""
    try:
        import psutil
        import win32api

        for proc in psutil.process_iter(["name", "exe"]):
            if (proc.info.get("name") or "").lower() == "weixin.exe" and proc.info.get("exe"):
                info = win32api.GetFileVersionInfo(proc.info["exe"], "\\")
                ms, ls = int(info["FileVersionMS"]), int(info["FileVersionLS"])
                return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except Exception:
        pass
    data = read_json(BUILD_STATE_PATH)
    if not isinstance(data, dict):
        return None
    for key in ("exeFileVersion", "build"):
        build = str(data.get(key) or "")
        if BUILD_RE.fullmatch(build):
            return build
    return None


def read_dll_build() -> str | None:
    """P1's current build (weixin.dll folder name, state/weixin-build.json).

    P1 compares selftest.json ``weixinBuild`` with this value, so it is what
    the state file reports.  None when the file is missing/invalid or its
    ``pid`` is no longer a running Weixin.exe (stale record)."""
    data = read_json(BUILD_STATE_PATH)
    if not isinstance(data, dict):
        return None
    build = str(data.get("build") or "")
    if not BUILD_RE.fullmatch(build):
        return None
    pid = data.get("pid")
    if pid:
        try:
            import psutil
        except ImportError:
            return build
        try:
            if psutil.Process(int(pid)).name().lower() != "weixin.exe":
                return None
        except Exception:
            return None
    return build


@contextmanager
def run_lock(path: Path | None = None):
    """Non-blocking single-instance lock; yields False if another run holds it."""
    path = path or RUN_LOCK_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    locked = False
    try:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            locked = False
        yield locked
    finally:
        if locked:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


# --------------------------------------------------------------------------
# bridge + HTTP layers (stubbed in tests)
# --------------------------------------------------------------------------

class BridgeResult(dict):
    """{"ok": bool, "data": ..., "error": str|None, "stage": str|None}"""

    @property
    def ok(self) -> bool:
        return bool(self.get("ok"))

    @property
    def data(self):
        return self.get("data")


class SubprocessBridge:
    """One bridge_worker.py process per operation, exactly like gateway._run_worker.

    bridge_worker.main() takes the cross-process bridge lock (15 s wait) around
    each non-probe operation and releases it when the process exits, so the
    self-test never holds the lock between operations.
    """

    def __init__(self, python: str | None = None, worker: Path = WORKER_PATH):
        self.python = python or sys.executable
        self.worker = worker

    def _once(self, operation: str, payload: dict, timeout: float) -> BridgeResult:
        env = os.environ.copy()
        env["WECHAT_GATEWAY_HOME"] = str(RUNTIME_HOME)
        env["PYTHONUTF8"] = "1"
        try:
            proc = subprocess.run(
                [self.python, str(self.worker), operation],
                input=json.dumps(payload or {}, ensure_ascii=False), text=True, encoding="utf-8",
                errors="replace", capture_output=True, timeout=timeout, env=env, cwd=str(self.worker.parent),
                creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
            )
        except subprocess.TimeoutExpired:
            return BridgeResult(ok=False, data=None, error=f"worker timed out after {timeout:.0f}s",
                                stage="worker_timeout", dispatchAttempted=None)
        except OSError as exc:
            return BridgeResult(ok=False, data=None, error=f"worker did not start: {exc}",
                                stage="worker_start", dispatchAttempted=False)
        line = next((row for row in reversed((proc.stdout or "").splitlines())
                     if row.startswith(RESULT_PREFIX)), None)
        if not line:
            return BridgeResult(ok=False, data=None, stage="worker_result", dispatchAttempted=None,
                                error=f"no result (exit={proc.returncode}): {(proc.stderr or '')[-300:]}")
        try:
            result = json.loads(line[len(RESULT_PREFIX):])
        except ValueError as exc:
            return BridgeResult(ok=False, data=None, stage="worker_result", dispatchAttempted=None,
                                error=f"unparseable result: {exc}")
        if result.get("ok"):
            return BridgeResult(ok=True, data=result.get("data"), error=None, stage=None)
        details = result.get("data") if isinstance(result.get("data"), dict) else {}
        return BridgeResult(ok=False, data=details, error=str(result.get("error") or "bridge failed")[:400],
                            stage=details.get("stage"), dispatchAttempted=details.get("dispatchAttempted"))

    def run(self, operation: str, payload: dict | None = None, timeout: float = 90.0) -> BridgeResult:
        result = self._once(operation, payload or {}, timeout)
        if not result.ok and result.get("stage") == "bridge_lock":
            # The gateway was busy (15 s lock wait).  Lock wait never dispatches;
            # one retry after a pause is safe for every operation.
            time.sleep(20)
            result = self._once(operation, payload or {}, timeout)
        return result


class GatewayClient:
    """Loopback client for the owner's filehelper text writes only."""

    def __init__(self, base_url: str = GATEWAY_URL, key_path: Path = API_KEY_PATH):
        self.base_url = base_url.rstrip("/")
        self.key_path = key_path

    def _key(self) -> str:
        key = self.key_path.read_text(encoding="utf-8").strip()
        if len(key) < 32:
            raise ValueError("api-key.txt is invalid")
        return key

    def _request(self, method: str, path: str, body: dict | None = None, headers: dict | None = None,
                 timeout: float = 30.0):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(self.base_url + path, data=data, method=method)
        request.add_header("X-API-Key", self._key())
        if data is not None:
            request.add_header("Content-Type", "application/json; charset=utf-8")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            payload = {"raw": raw[:300].decode("utf-8", "replace")}
        return status, payload

    def send_filehelper_text(self, text: str, idempotency_key: str, *, poll_seconds: float = 150.0,
                             poll_interval: float = 3.0) -> dict:
        """POST /v1/messages/text to filehelper, then poll /v1/outbound until final."""
        if not KEY_RE.fullmatch(idempotency_key):
            raise ValueError("bad idempotency key")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        status, payload = self._request(
            "POST", "/v1/messages/text", {"receiver": FILEHELPER, "text": text},
            {"Idempotency-Key": idempotency_key, "X-Text-SHA256": digest, "Prefer": "respond-async"},
            timeout=60.0)
        result = {"httpStatus": status, "status": payload.get("status"), "verified": payload.get("verified"),
                  "error": payload.get("error")}
        if status not in (200, 202):
            return result
        deadline = time.monotonic() + poll_seconds
        while str(result.get("status") or "") == "pending" and time.monotonic() < deadline:
            time.sleep(poll_interval)
            try:
                code, row = self._request("GET", f"/v1/outbound?key={idempotency_key}", timeout=20.0)
            except (OSError, urllib.error.URLError) as exc:
                result["pollError"] = f"{type(exc).__name__}: {exc}"[:200]
                continue
            if code == 200 and isinstance(row, dict):
                result["status"] = row.get("status")
                detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
                result["verified"] = bool(detail.get("verified")) or row.get("status") == "verified"
                result["error"] = detail.get("error") or row.get("error")
        return result


# --------------------------------------------------------------------------
# the runner
# --------------------------------------------------------------------------

def _feature(status: str, detail: str, now: datetime) -> dict:
    return {"status": status, "checkedAt": iso(now), "detail": str(detail)[:300]}


def _unsupported(result: BridgeResult) -> bool:
    return not result.ok and "Unsupported operation" in str(result.get("error") or "")


def _rows(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        return data["data"]
    return None


PARTIAL_STAGES = frozenset({"partial", "notInSessionList", "unread_guard", "restore_plan", "no_session"})
# Refusals made before any UI step because of the candidate's own state; with
# several configured candidates the next one is tried.
GUARD_STAGES = frozenset({"notInSessionList", "unread_guard", "restore_plan", "no_session"})
# The check a guard fails to say why it refused (P3 send_text_preflight adds
# a failed "unread_guard" / "session_row" check; P8 guards add none).
GUARD_CHECKS = frozenset({"unread_guard", "session_row", "restore_plan", "no_session"})
COSMETIC_CHECKS = frozenset({"sessionListPosition"})
# P8 needs >= 180 s for agentx_preflight (cleanup always runs; worst case ~150 s).
AGENTX_PREFLIGHT_TIMEOUT = 200


def _preflight_verdict(result: BridgeResult) -> tuple[str, str, bool]:
    """(status, detail, unsafe) for the shared preflight result shape.

    A worker-level failure (timeout, no result line, exception) is UNSAFE
    unless it proves nothing was touched: stage in UNTOUCHED_STAGES or
    dispatchAttempted False.  A worker killed mid-action may have left a menu
    or dialog open.
    """
    if _unsupported(result):
        return "skip", "operation not deployed on this gateway", False
    if not result.ok:
        stage = result.get("stage") or "error"
        if stage == "run_deadline":
            return "skip", f"{DEADLINE_MARK}: {result.get('error')}", False
        untouched = stage in UNTOUCHED_STAGES or result.get("dispatchAttempted") is False
        return "fail", f"{stage}: {result.get('error')}", not untouched
    data = result.data if isinstance(result.data, dict) else {}
    stage = str(data.get("stage") or "")
    if data.get("changed") not in (False, None):
        return "fail", f"preflight reported changed={data.get('changed')!r}", True
    checks = [c for c in data.get("checks") or [] if isinstance(c, dict)]
    failed = [c.get("name") for c in checks if not c.get("ok")]
    if data.get("ok") is True:
        return "pass", f"stage={stage or 'ok'}; {len(checks)} checks", False
    if stage == "not_available":
        return "skip", "preflight not available", False
    # The session list cannot always be put back cell-for-cell (opening a chat
    # can reorder it once); P8 reports it as a check, it is not a feature fault.
    real_failed = [n for n in failed if n not in COSMETIC_CHECKS
                   and not (stage in GUARD_STAGES and n in GUARD_CHECKS)]
    note = "; session list order changed" if not real_failed and any(
        n in COSMETIC_CHECKS for n in failed) else ""
    if failed and not real_failed and stage in COSMETIC_CHECKS:
        # P8 replaced "complete"/"partial" with the cosmetic check's name.
        stage = "partial" if data.get("scope") else "complete"
        if stage == "complete":
            return "pass", f"stage=complete{note}; {len(checks)} checks", False
    if stage in PARTIAL_STAGES and not real_failed:
        # P8 by design: a null target proves only the entry points ("partial");
        # a guard refused before any UI step (chat not in the session list,
        # unread messages, no restorable open chat).  None is a feature fault;
        # record skip with what was and was not verified.
        if stage == "partial":
            missing = data.get("notVerified") or data.get("scope") or []
            if isinstance(missing, (list, tuple)):
                missing = ",".join(map(str, missing))
            return "skip", f"partial: {len(checks)} checks ok; not verified: {missing or '-'}{note}"[:300], False
        why = data.get("error") or "; ".join(
            f"{c.get('name')}={c.get('detail')}" for c in checks if not c.get("ok")) or "-"
        return "skip", f"{stage}: refused before touching the UI: {why}"[:300], False
    if stage == "requires_typing":
        # P8 send_at: the @ picker only appears after typing '@', which a
        # preflight never does, so it always ends here with a failing
        # mentionPicker check.  Everything up to that point is the proof.
        others = [c for c in checks if c.get("name") != "mentionPicker"
                  and c.get("name") not in COSMETIC_CHECKS]
        if others and all(c.get("ok") for c in others) and any(c.get("name") == "groupInput" for c in others):
            return "pass", f"group input located ({len(others)} checks); @ picker requires typing (not exercised)", False
    return "fail", f"stage={stage}; failed={','.join(map(str, failed)) or '-'}", stage == "unsafe_state"


def target_list(value, *, group: bool, dropped: list | None = None) -> list[str]:
    """safeTargets value -> list of ids (one id or a list).

    Ids that cannot be used are left out and, when ``dropped`` is given,
    reported there as "id: reason" so a config mistake is visible.
    """
    items = value if isinstance(value, (list, tuple)) else [value]
    out = []
    for item in items:
        if item is None or (isinstance(item, str) and not item.strip()):
            continue
        reason = None
        if not isinstance(item, str):
            reason = "not a string"
        else:
            item = item.strip()
            if item == FILEHELPER:
                reason = "filehelper is not a real-person target"
            elif not TARGET_ID_RE.fullmatch(item):
                reason = "malformed id"
            elif item.endswith("@chatroom") != group:
                reason = "expected a group id" if group else "expected a friend id, not a group"
        if reason:
            if dropped is not None:
                dropped.append(f"{str(item)[:40]}: {reason}")
            continue
        if item not in out:
            out.append(item)
    return out


def fold_marker_in_flight(marker: dict, now: float | None = None) -> bool:
    """A marker written by a send that may still be running (recent, or its
    worker process is alive) is not a leftover yet."""
    now = time.time() if now is None else now
    try:
        if now - float(marker.get("at") or 0) < 120:
            return True
    except (TypeError, ValueError):
        pass
    pid = marker.get("pid")
    if isinstance(pid, int) and pid > 0:
        try:
            import psutil
            proc = psutil.Process(pid)
            return "bridge_worker.py" in " ".join(proc.cmdline())
        except Exception:
            return False
    return False


def idle_threshold(raw) -> float:
    """ownerIdleSeconds: only an explicit number 0 disables the gate; anything
    unusable (null, true/false, NaN, negative, text) means the 300 s default."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return 300.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 300.0
    if value != value or value in (float("inf"), float("-inf")) or value < 0:
        return 300.0
    return value


def owner_idle_seconds() -> float | None:
    """Seconds since the last keyboard/mouse input in this interactive session
    (GetLastInputInfo); None where it cannot be read.  Posted window messages
    do not count as input, so the self-test cannot reset it itself."""
    try:
        import ctypes
        from ctypes import wintypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        return ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0
    except Exception:
        return None


PROFILE_OPS = frozenset({"remark", "labels", "phone", "create_label"})


def _target_note(detail: str, used: str | None, refused: list[str]) -> str:
    """Detail plus which configured target was used / passed over; the
    annotation is kept whole and the detail is shortened to fit 300 chars."""
    note = ""
    if used:
        note += f" [target {used}]"
    if refused:
        note += " [passed over " + ", ".join(refused) + "]"
    note = note[:200]
    detail = str(detail or "")
    room = 300 - len(note)
    if len(detail) > room:
        detail = detail[:max(room - 1, 0)] + "…"
    return detail + note


def _untouched(result: BridgeResult) -> bool:
    """True when the op provably never reached the UI (lock wait, validation, ...)."""
    if result is None:
        return True
    if not result.ok:
        return result.get("stage") in UNTOUCHED_STAGES or result.get("dispatchAttempted") is False
    data = result.data if isinstance(result.data, dict) else {}
    return str(data.get("stage") or "") in ("validation", "not_available")


def _guarded(result: BridgeResult) -> str | None:
    """The guard stage when the worker refused before touching the UI, else None."""
    if not result.ok or not isinstance(result.data, dict):
        return None
    data = result.data
    stage = str(data.get("stage") or "")
    if data.get("ok") is True or stage not in GUARD_STAGES:
        return None
    if data.get("changed") not in (False, None):
        return None
    if any(isinstance(c, dict) and not c.get("ok") and c.get("name") not in GUARD_CHECKS
           for c in data.get("checks") or []):
        return None
    return stage


class SelfTest:
    def __init__(self, bridge=None, gateway=None, *, config: dict | None = None,
                 clock=utc_now, build_reader=read_weixin_build, dll_build_reader=read_dll_build,
                 no_writes: bool = False, idle_reader=None):
        self.config = config if config is not None else load_config()
        self.bridge = bridge or SubprocessBridge()
        self.gateway = gateway or GatewayClient(self.config.get("gatewayUrl") or GATEWAY_URL)
        self.clock = clock
        self.build_reader = build_reader
        self.dll_build_reader = dll_build_reader
        self.no_writes = no_writes
        self.idle_reader = idle_reader or owner_idle_seconds
        self._deadline: datetime | None = None
        self._deadline_hit: str | None = None
        self._attempt: dict = {}

    # -- cheap check -------------------------------------------------------
    def run(self, force: bool = False) -> dict:
        now = self.clock()
        probe_result = self.bridge.run("probe", {}, timeout=60)
        probe = probe_result.data if probe_result.ok and isinstance(probe_result.data, dict) else {}
        build = self.build_reader()
        previous = read_json(SELFTEST_PATH)
        previous = previous if isinstance(previous, dict) else None
        prev_attempt = read_json(ATTEMPT_PATH)
        allow, _ = load_allowlist()
        allowlisted = (build in allow["builds"]) if (allow and build) else None
        run_full, trigger, reason = decide_full(
            now, build, previous, force, prev_attempt,
            writes_possible=not self.no_writes and not ui_writes_off() and writes_paused() is None,
            allowlisted=allowlisted)
        ready, ready_detail = ui_ready(probe)
        decision = "idle"
        if run_full and not ready and not force:
            decision, reason = "deferred", f"{reason}; deferred: {ready_detail}"
        elif run_full:
            decision = "full"
        check = {"checkedAt": iso(now), "weixinBuild": build, "uiReady": ready, "uiDetail": ready_detail,
                 "decision": decision, "trigger": trigger, "reason": reason,
                 "probeError": None if probe_result.ok else probe_result.get("error")}
        atomic_write_json(LAST_CHECK_PATH, check)
        LOG.info("cheap check: build=%s ui=%s decision=%s (%s)", build, ready_detail, decision, reason)
        if decision != "full":
            return check
        self._attempt = {"weixinBuild": build, "startedAt": iso(now), "trigger": trigger,
                         "writes": carried_writes(prev_attempt, previous, build, now, force)}
        atomic_write_json(ATTEMPT_PATH, self._attempt)
        state = self.full(trigger, build, probe_result, previous)
        check["overall"] = state["overall"]
        return check

    # -- deadline-aware bridge call -----------------------------------------
    def _seconds_left(self) -> float:
        if self._deadline is None:
            return float("inf")
        return (self._deadline - self.clock()).total_seconds()

    def _call(self, operation: str, payload: dict, timeout: float) -> BridgeResult:
        """bridge.run, but never START an operation that could outlive the run budget."""
        if self._seconds_left() < timeout + LOCK_RETRY_SLACK:
            self._deadline_hit = self._deadline_hit or operation
            return BridgeResult(ok=False, data={"stage": "run_deadline", "dispatchAttempted": False},
                                error=f"{DEADLINE_MARK} before {operation}", stage="run_deadline",
                                dispatchAttempted=False)
        return self.bridge.run(operation, payload, timeout=timeout)

    def _record_write(self, kind: str) -> None:
        """Remember in selftest-attempt.json that a write was dispatched, BEFORE
        dispatching it, so a killed run's retry never repeats it the same day."""
        if not self._attempt.get("startedAt"):
            return
        self._attempt.setdefault("writes", {})[kind] = iso(self.clock())
        try:
            atomic_write_json(ATTEMPT_PATH, self._attempt)
        except OSError:
            LOG.exception("could not record %s write in selftest-attempt.json", kind)

    # -- full run ----------------------------------------------------------
    def full(self, trigger: str, build: str | None, probe_result: BridgeResult, previous: dict | None) -> dict:
        started = self.clock()
        self._deadline = started + RUN_BUDGET
        self._deadline_hit = None
        run_id = uuid.uuid4().hex[:12]
        features: dict = {}
        notes: dict = {"runId": run_id}
        call = self._call

        def mark(key, status, detail):
            features[key] = _feature(status, detail, self.clock())

        marked_read: list[dict] = []

        # ---- reads -------------------------------------------------------
        own = None
        self_res = call("self", {}, timeout=90)
        if self_res.ok and isinstance(self_res.data, dict):
            own = str(self_res.data.get("username") or "")
        contacts = call("contacts", {"limit": 5}, timeout=90)
        chats = call("chats", {"limit": 5}, timeout=90)
        problems = []
        if not own or (self.config["ownerWxid"] and own != self.config["ownerWxid"]):
            problems.append("self is not the owner account" if own else f"self failed: {self_res.get('error')}")
        for name, res in (("contacts", contacts), ("chats", chats)):
            rows = _rows(res.data) if res.ok else None
            if not rows:
                problems.append(f"{name}: {res.get('error') or 'no rows'}")
        mark("reads.contacts", "fail" if problems else "pass",
             "; ".join(problems) if problems else "self/contacts/chats ok")
        owner_ok = bool(own) and (not self.config["ownerWxid"] or own == self.config["ownerWxid"])
        self.detected_self = own

        res = call("history_page", {"chatId": FILEHELPER, "limit": 5}, timeout=90)
        rows = _rows(res.data) if res.ok else None
        mark("reads.history", "pass" if rows is not None else "fail",
             f"{len(rows)} rows" if rows is not None else f"{res.get('stage')}: {res.get('error')}")

        res = call("agentx_search_status", {}, timeout=60)
        data = res.data if res.ok and isinstance(res.data, dict) else {}
        if _unsupported(res):
            mark("reads.search", "skip", "search module not deployed")
        elif data.get("ready") and not data.get("stale"):
            mark("reads.search", "pass", f"state={data.get('state')}")
        else:
            mark("reads.search", "fail", f"state={data.get('state')} stale={data.get('stale')} "
                                         f"err={res.get('error') or data.get('error')}")

        for key, op in (("reads.attachments", "attachments"), ("reads.media", "media")):
            res = call(op, {"chatId": FILEHELPER, "limit": 5}, timeout=90)
            rows = _rows(res.data) if res.ok else None
            mark(key, "pass" if rows is not None else "fail",
                 f"{len(rows)} rows" if rows is not None else f"{res.get('stage')}: {res.get('error')}")

        res = call("agentx_events", {"scan": False}, timeout=90)
        if _unsupported(res):
            mark("reads.events", "skip", "events module not deployed")
        else:
            ok = res.ok and isinstance(res.data, dict)
            mark("reads.events", "pass" if ok else "fail",
                 f"coverage={res.data.get('coverage')}" if ok else f"{res.get('stage')}: {res.get('error')}")

        res = call("key_selfcheck", {}, timeout=120)
        data = res.data if isinstance(res.data, dict) else {}
        if _unsupported(res) or data.get("stage") == "not_available":
            mark("db.keys", "skip", "key_selfcheck not available")
        elif res.ok and data.get("ok") is True:
            mark("db.keys", "pass", f"checked={data.get('checked')} unverifiable={len(data.get('unverifiable') or [])}")
        else:
            mark("db.keys", "fail", f"mismatched={data.get('mismatched')} {data.get('detail') or res.get('error')}")

        # ---- UI preflights -----------------------------------------------
        ready, ready_detail = ui_ready(probe_result.data if probe_result.ok else None)
        mark("ui.attach", "pass" if ready else "fail",
             ready_detail if probe_result.ok else f"probe failed: {probe_result.get('error')}")
        unsafe = None  # set when a preflight may have left the UI in an unknown state
        staged = None
        dry_ok = False
        skip_kind = None
        try:
            ui_keys = ["ui.navigate", "send.group_preflight", "send_at", "create_group"] + \
                      [k for k, _, _ in AGENTX_PREFLIGHT_TARGETS]
            if not ready:
                for key in ui_keys:
                    mark(key, "fail", f"UI not attached: {ready_detail}")
            else:
                res = call("send_text_preflight", {"receiver": FILEHELPER}, timeout=120)
                status, detail, bad = _preflight_verdict(res)
                mark("ui.navigate", status, detail)
                unsafe = "send_text_preflight" if bad else None

                if unsafe is None:
                    try:
                        staged = self._stage_file(build, started)
                    except Exception as exc:
                        notes["stageError"] = f"{type(exc).__name__}: {exc}"[:200]
                    if staged and owner_ok:
                        res = call("send_file_dry_run", self._file_payload(staged), timeout=150)
                        dry_ok = res.ok and isinstance(res.data, dict) and bool(res.data.get("dryRun"))
                        notes["fileDryRun"] = "ok" if dry_ok else f"{res.get('stage')}: {res.get('error')}"[:200]
                        if not res.ok and res.get("stage") not in UNTOUCHED_STAGES \
                                and res.get("dispatchAttempted") is not False:
                            # the dry run drives the file dialog; a worker that
                            # died mid-dialog may have left it open
                            unsafe = "send_file_dry_run"
                    elif staged:
                        notes["fileDryRun"] = "skipped: owner account not confirmed"

                targets = self.config.get("safeTargets") or {}
                idle_needed = idle_threshold(self.config.get("ownerIdleSeconds", 300))
                friend_drops = []
                friends = target_list(targets.get("profile_friend"), group=False, dropped=friend_drops)

                def owner_busy():
                    """Why a real person's chat must not be touched now, else None."""
                    if idle_needed <= 0:
                        return None
                    try:
                        idle = self.idle_reader()
                    except Exception:
                        idle = None
                    if idle is None:
                        return "owner_activity_unknown"
                    if idle < idle_needed:
                        return f"owner_active(idle {int(idle)}s)"
                    return None

                def chat_tail(chat_id):
                    res = call("history_page", {"chatId": chat_id, "limit": 5}, timeout=90)
                    data = res.data if res.ok and isinstance(res.data, dict) else {}
                    rows = data.get("data")
                    return rows if isinstance(rows, list) else None

                def row_seq(row):
                    try:
                        return int(row.get("sort_seq"))
                    except (AttributeError, TypeError, ValueError):
                        return None

                def newest_seq(rows):
                    seqs = [q for q in (row_seq(r) for r in rows) if q is not None]
                    return max(seqs) if seqs else 0

                def note_marked_read(chat_id, before):
                    try:
                        return count_marked_read(chat_id, before)
                    except Exception:
                        LOG.exception("marked-read check for %s failed", chat_id)
                        return 0

                def count_marked_read(chat_id, before):
                    """Count messages from others that arrived while a test had the
                    chat open and are read now (opening a chat marks it read)."""
                    if before is None:
                        return 0
                    after = chat_tail(chat_id)
                    if not after:
                        return 0
                    base = newest_seq(before)
                    fresh = [r for r in after if isinstance(r, dict) and (row_seq(r) or 0) > base
                             and str(r.get("sender_username") or "") not in ("", own or OWNER_WXID)]
                    if not fresh:
                        return 0
                    unread = None
                    listing = call("chats", {"limit": 80}, timeout=120)
                    rows = listing.data if listing.ok else None
                    rows = rows.get("data") if isinstance(rows, dict) else rows
                    for row in rows if isinstance(rows, list) else []:
                        if isinstance(row, dict) and row.get("chatId") == chat_id:
                            try:
                                unread = int(row.get("unread") or 0)
                            except (TypeError, ValueError):
                                unread = None
                    if unread is None:
                        # Cannot tell whether they are still unread: say so, never claim it.
                        marked_read.append({"chat": chat_id, "count": len(fresh), "unverified": True,
                                            "at": iso(self.clock())})
                        return len(fresh)
                    count = max(0, len(fresh) - unread)
                    if count:
                        marked_read.append({"chat": chat_id, "count": count, "at": iso(self.clock())})
                    return count

                def try_candidates(op_name, payloads, timeout, leave=None):
                    """Run op_name per (label, payload, real_chat) in order.  A real
                    person's chat is skipped while the owner is active; a candidate
                    the worker refused before any UI step (guard) is passed over.
                    ``leave(res)`` runs after an op that touched the UI and before
                    the marked-read check (the chat must be left first)."""
                    refused, res, marked = [], None, 0
                    for index, (label, payload, real_chat) in enumerate(payloads):
                        last = index == len(payloads) - 1
                        before = None
                        if real_chat:
                            busy = owner_busy()
                            if busy:
                                refused.append(f"{label}:{busy}")
                                continue
                            before = chat_tail(real_chat)
                        res = call(op_name, payload, timeout=timeout)
                        stage = _guarded(res)
                        touched = stage is None and not _untouched(res)
                        if touched and leave is not None:
                            leave(res)
                        if real_chat and touched:
                            marked += note_marked_read(real_chat, before)
                        if stage is None or last:
                            used = label if (stage is None and len(payloads) > 1
                                             or real_chat) and res.get("stage") != "run_deadline" else None
                            return res, used, refused, marked
                        refused.append(f"{label}:{stage}")
                    return res, None, refused, marked

                def record(key, res, used, refused, marked, config_note=""):
                    if res is None:
                        mark(key, "skip", _target_note("not run: the owner was using this PC", None, refused))
                        return False
                    status, detail, bad = _preflight_verdict(res)
                    if marked:
                        detail = f"{detail}; {marked} new message(s) marked read while open"
                    if config_note:
                        status = "fail" if status != "fail" or not bad else status
                        detail = f"{detail}; config: {config_note}"
                    mark(key, status, _target_note(detail, used, refused))
                    return bad

                for key, op, target in AGENTX_PREFLIGHT_TARGETS:
                    if unsafe:
                        mark(key, "skip", f"aborted: {unsafe} left an unsafe UI state")
                        continue
                    payloads = []
                    if op in PROFILE_OPS:
                        # A configured friend proves the whole dialog; the
                        # owner's own card (target null) only its entry points.
                        payloads += [(f, {"op": op, "target": f}, f) for f in friends]
                    payloads.append((target or "default", {"op": op, "target": target}, None))
                    res, used, refused, marked = try_candidates("agentx_preflight", payloads,
                                                                AGENTX_PREFLIGHT_TIMEOUT)
                    note = "; ".join(friend_drops) if op in PROFILE_OPS and friend_drops else ""
                    if record(key, res, used, refused, marked, note):
                        unsafe = f"agentx_preflight {op}"

                optional = (
                    ("send.group_preflight", "group_text", "send_text_preflight", "receiver"),
                    ("send_at", "send_at", "agentx_preflight", "target"),
                    ("create_group", "create_group_member", "create_group_preflight", "memberWxid"),
                )
                for key, cfg_key, op, field in optional:
                    drops = []
                    candidates = target_list(targets.get(cfg_key), group=cfg_key != "create_group_member",
                                             dropped=drops)
                    if not candidates:
                        if drops:
                            mark(key, "fail", f"safeTargets.{cfg_key} has no usable id: " + "; ".join(drops))
                        else:
                            mark(key, "skip", f"no safe target configured (safeTargets.{cfg_key})")
                        continue
                    if unsafe:
                        mark(key, "skip", f"aborted: {unsafe} left an unsafe UI state")
                        continue
                    payloads = []
                    for candidate in candidates:
                        payload = {field: candidate}
                        if op == "agentx_preflight":
                            payload["op"] = "send_at"
                        # create_group opens the picker only; the member's chat is never opened.
                        payloads.append((candidate, payload, candidate if op != "create_group_preflight" else None))
                    if op == "create_group_preflight" and owner_busy():
                        mark(key, "skip", f"not run: {owner_busy()}")
                        continue
                    returned = {"failed": False}

                    def leave_group(res, returned=returned):
                        # P3's probe leaves the group open (no restore).  Go back to
                        # filehelper at once: a cleanup step, so it is not refused
                        # by the run budget like a new test step would be.
                        # Also when the fold-back already closed the group: the next
                        # preflights (send_at) need an open chat they can restore,
                        # and opening filehelper with no chat open works (live
                        # 2026-11-09, list expanded and folded).
                        back = None
                        for attempt in range(2):
                            if attempt:
                                time.sleep(RETURN_RETRY_PAUSE_S)  # the bridge was busy with another op
                            try:
                                back = self.bridge.run("send_text_preflight", {"receiver": FILEHELPER}, timeout=120)
                            except Exception as exc:
                                back = BridgeResult(ok=False, data={}, error=f"{type(exc).__name__}: {exc}")
                            if not _untouched(back):
                                break
                        if _preflight_verdict(back)[0] != "pass":
                            # A busy bridge never touched the UI: a plain failure, not unsafe.
                            returned["failed"] = "busy" if _untouched(back) else True

                    res, used, refused, marked = try_candidates(
                        op, payloads, AGENTX_PREFLIGHT_TIMEOUT if op == "agentx_preflight" else 150,
                        leave=leave_group if op == "send_text_preflight" else None)
                    if returned["failed"] == "busy":
                        mark(key, "fail", _target_note("group preflight done, but the return to filehelper was "
                                                       "blocked by a busy bridge", used, refused))
                        continue
                    if returned["failed"]:
                        mark(key, "fail", _target_note("could not return to filehelper after the group preflight",
                                                       used, refused))
                        unsafe = "send_text_preflight (return to filehelper)"
                        continue
                    if record(key, res, used, refused, marked, "; ".join(drops)):
                        unsafe = f"{op} ({cfg_key})"

            # ---- the two real writes (owner's filehelper only) ------------
            paused = writes_paused()
            switch_off = ui_writes_off()
            skip_reason = None
            if self.no_writes:
                skip_kind, skip_reason = "no_writes", "writes disabled (--no-writes)"
            elif switch_off:
                skip_kind, skip_reason = "switch_off", switch_off
            elif paused:
                skip_kind, skip_reason = "paused", paused
            elif unsafe:
                skip_kind, skip_reason = "unsafe", f"aborted: {unsafe} left an unsafe UI state"
            elif not owner_ok:
                skip_kind, skip_reason = "owner", "owner account not confirmed by self read"
            if skip_reason:
                mark("send.text", "skip", skip_reason)
                mark("send.file", "skip", skip_reason)
            elif not ready:
                mark("send.text", "fail", f"not attempted: UI not attached ({ready_detail})")
                mark("send.file", "fail", f"not attempted: UI not attached ({ready_detail})")
            else:
                done = self._attempt.get("writes") or {}
                if done.get("text"):
                    mark("send.text", "skip", f"already sent by the unfinished attempt at {done['text']}")
                else:
                    self._write_text(build, started, run_id, features, mark)
                if done.get("file"):
                    mark("send.file", "skip", f"already sent by the unfinished attempt at {done['file']}")
                else:
                    self._write_file(build, staged, dry_ok, notes, mark)
        finally:
            if staged:
                shutil.rmtree(staged["dir"], ignore_errors=True)

        # A step not started because of the run budget is a skip, not a failure.
        for key, value in list(features.items()):
            if value.get("status") == "fail" and DEADLINE_MARK in str(value.get("detail") or ""):
                value["status"] = "skip"
        for key in FEATURES:
            features.setdefault(key, _feature("skip", "not checked", self.clock()))
        finished = self.clock()
        dll_build = None
        try:
            dll_build = self.dll_build_reader()
        except Exception:
            LOG.exception("reading state/weixin-build.json failed")
        baseline = push_baseline(previous)
        overall = aggregate_overall(features, unsafe)
        if self._deadline_hit and overall == "pass":
            overall = "degraded"  # part of the feature set was not proven this run
        state = {
            # weixinBuild: P1's build (weixin.dll folder), which P1 compares
            # with its current build; exeFileVersion: the allowlist key.
            "schema": SCHEMA, "weixinBuild": dll_build or build, "exeFileVersion": build,
            "startedAt": iso(started), "finishedAt": iso(finished),
            "trigger": trigger, "overall": overall,
            "features": {k: features[k] for k in FEATURES},
            "runId": run_id,
            "unsafeUi": unsafe,
            "writesSkipped": {"kind": skip_kind, "reason": skip_reason[:200]} if skip_kind else None,
            "lastPushed": baseline,
        }
        if marked_read:
            state["markedRead"] = marked_read
        # bridge_worker writes this before expanding the pinned fold and removes
        # it after a verified fold-back: still there = a worker was killed (or
        # could not fold back) and the owner's list may be left expanded.
        fold_marker = read_json(STICKY_FOLD_MARKER_PATH)
        if isinstance(fold_marker, dict) and not fold_marker_in_flight(fold_marker):
            state["stickyFoldMarker"] = fold_marker
        # Notices not yet told to the owner (push disabled, paused, blocked, or
        # a --no-writes run) are carried until a summary push succeeds.
        carried = (previous or {}).get("pendingMarkedRead") if isinstance(previous, dict) else None
        pending = (list(carried) if isinstance(carried, list) else []) + list(marked_read)
        if pending:
            state["pendingMarkedRead"] = pending[-20:]
        if self._deadline_hit:
            state["deadline"] = {"budgetMinutes": RUN_BUDGET.total_seconds() / 60,
                                 "firstSkipped": self._deadline_hit}
        if features["send.file"]["status"] == "pass":
            evidence = notes.get("fileEvidence") or {}
            tested = evidence.get("weixinBuild")
            if not tested:
                try:
                    tested = self.build_reader()
                except Exception:
                    tested = None
            if tested != build:
                changed, detail = False, (f"build changed during run (file round trip on {tested}, "
                                          f"run started on {build}); not allowlisted")
            else:
                try:
                    changed, detail = update_allowlist(build, evidence, finished)
                except Exception as exc:
                    changed, detail = False, f"allowlist update failed: {type(exc).__name__}: {exc}"
            state["allowlist"] = {"changed": changed, "detail": detail[:200]}
        if notes.get("fileDryRun"):
            state["fileDryRun"] = notes["fileDryRun"]
        atomic_write_json(SELFTEST_PATH, state)
        self._archive(state)
        LOG.info("full run %s: overall=%s", run_id, state["overall"])
        if should_push_summary(baseline, state):
            blocked = None
            if unsafe:
                blocked = f"not pushed: {unsafe} left an unsafe UI state"
            elif not owner_ok:
                blocked = "not pushed: owner account not confirmed by self read"
            elif not ready:
                blocked = f"not pushed: UI not attached ({ready_detail})"
            push = {"pushed": False, "reason": blocked} if blocked else \
                self._push_summary(state, baseline, run_id)
            state["summaryPush"] = push
            if push.get("pushed"):
                state["lastPushed"] = {"overall": state["overall"], "weixinBuild": state["weixinBuild"],
                                       "at": iso(self.clock())}
            if push.get("delivered"):
                # Notices are cleared only once the owner surely got the message.
                state.pop("pendingMarkedRead", None)
                if state.get("stickyFoldMarker") and read_json(STICKY_FOLD_MARKER_PATH) == state["stickyFoldMarker"]:
                    try:
                        STICKY_FOLD_MARKER_PATH.unlink(missing_ok=True)  # the owner has been told
                    except OSError:
                        pass
            atomic_write_json(SELFTEST_PATH, state)
        return state

    # -- helpers -------------------------------------------------------------
    def _stage_file(self, build: str | None, now: datetime) -> dict:
        safe_build = build if build and BUILD_RE.fullmatch(build) else "unknown"
        folder = SELFTEST_UPLOAD_DIR / uuid.uuid4().hex
        folder.mkdir(parents=True, exist_ok=False)
        path = folder / f"selftest-{safe_build}.txt"
        content = f"selftest file {safe_build} {iso(now)} {secrets.token_hex(8)}\n".encode("utf-8")
        path.write_bytes(content)
        resolved = path.resolve(strict=True)
        return {"dir": folder, "path": str(resolved), "name": resolved.name,
                "sha256": hashlib.sha256(content).hexdigest(), "md5": hashlib.md5(content).hexdigest()}

    def _file_payload(self, staged: dict) -> dict:
        return {"receiver": FILEHELPER, "path": staged["path"], "fileName": staged["name"],
                "sha256": staged["sha256"], "expectedWxid": self.config["ownerWxid"] or getattr(self, "detected_self", "")}

    def _write_text(self, build, started, run_id, features, mark) -> None:
        if features.get("ui.navigate", {}).get("status") == "fail":
            mark("send.text", "fail", "not attempted: send_text_preflight failed")
            return
        if self._seconds_left() < TEXT_WRITE_BUDGET:
            self._deadline_hit = self._deadline_hit or "send.text"
            mark("send.text", "skip", f"{DEADLINE_MARK}: text write not started")
            return
        nonce = secrets.token_hex(6)
        text = f"selftest {build} {iso(started)} {nonce}"
        key = f"selftest-{run_id}-{nonce}"
        self._record_write("text")
        try:
            result = self.gateway.send_filehelper_text(text, key)
        except Exception as exc:
            mark("send.text", "fail", f"gateway request failed: {type(exc).__name__}: {exc}")
            return
        if result.get("status") == "verified" or result.get("verified") is True:
            mark("send.text", "pass", f"verified via /v1/outbound key={key}")
        else:
            mark("send.text", "fail", f"http={result.get('httpStatus')} status={result.get('status')} "
                                      f"err={result.get('error')}")

    def _write_file(self, build, staged, dry_ok, notes, mark) -> None:
        if not staged:
            mark("send.file", "fail", f"staging failed: {notes.get('stageError')}")
            return
        if not dry_ok:
            mark("send.file", "fail", f"not attempted: send_file_dry_run {notes.get('fileDryRun')}")
            return
        if self._seconds_left() < FILE_WRITE_BUDGET:
            self._deadline_hit = self._deadline_hit or "send.file"
            mark("send.file", "skip", f"{DEADLINE_MARK}: file write not started")
            return
        payload = dict(self._file_payload(staged), selfTest=True, readbackWait=12)
        self._record_write("file")
        res = self._call("send_file", payload, timeout=180)
        data = res.data if isinstance(res.data, dict) else {}
        tested_build = data.get("weixinBuild")  # bridge_worker.weixin_build() at dispatch
        if res.ok and data.get("verified"):
            readback = data.get("readback") or {}
            notes["fileEvidence"] = {"serverId": readback.get("serverId"), "fileName": staged["name"],
                                     "md5": staged["md5"], "weixinBuild": tested_build}
            mark("send.file", "pass", f"server confirmed serverId={readback.get('serverId')}")
            return
        if not res.ok and data.get("dispatchAttempted") is False:
            mark("send.file", "fail", f"refused before dispatch: {res.get('stage')}: {res.get('error')}")
            return
        # Dispatched (or unknown) but not confirmed yet: one more read-only
        # readback; NEVER resend.
        baseline = data.get("baselineSeq")
        if baseline is not None:
            extra = self.bridge.run("file_send_readback", {
                "receiver": FILEHELPER, "fileName": staged["name"], "md5": staged["md5"],
                "baselineSeq": int(baseline), "waitSec": 10}, timeout=90)
            if extra.ok and isinstance(extra.data, dict) and extra.data.get("verified"):
                notes["fileEvidence"] = {"serverId": extra.data.get("serverId"), "fileName": staged["name"],
                                         "md5": staged["md5"], "weixinBuild": tested_build}
                mark("send.file", "pass", f"server confirmed on late readback serverId={extra.data.get('serverId')}")
                return
        mark("send.file", "fail", f"not confirmed (indeterminate, not retried): "
                                  f"{res.get('stage') or 'readback'}: {res.get('error') or data.get('readback')}")

    def _push_summary(self, state: dict, baseline: dict | None, run_id: str) -> dict:
        if not self.config.get("pushSummary", True) or self.no_writes:
            return {"pushed": False, "reason": "disabled"}
        switch_off = ui_writes_off()
        if switch_off:
            return {"pushed": False, "reason": switch_off}
        paused = writes_paused()
        # A marked-read notice still goes out while paused (the gateway lets
        # filehelper text through WRITES_PAUSED); a plain summary does not.
        if paused and not self.config.get("pushSummaryWhenPaused") and not state.get("pendingMarkedRead"):
            return {"pushed": False, "reason": paused}
        text = summary_line(state, baseline)
        key = f"selftest-summary-{run_id}-{secrets.token_hex(4)}"
        try:
            result = self.gateway.send_filehelper_text(text, key, poll_seconds=60.0)
        except Exception as exc:
            return {"pushed": False, "reason": f"{type(exc).__name__}: {exc}"[:200]}
        accepted = result.get("httpStatus") in (200, 202)
        delivered = accepted and (result.get("status") in ("verified", "indeterminate") or result.get("verified") is True)
        return {"pushed": accepted, "delivered": delivered, "status": result.get("status"),
                "httpStatus": result.get("httpStatus"),
                **({} if accepted else {"reason": f"gateway refused: {result.get('error')}"[:200]})}

    def _archive(self, state: dict) -> None:
        try:
            folder = STATE_DIR / "selftest" / re.sub(r"[^0-9.]", "_", str(state.get("weixinBuild") or "unknown"))
            folder.mkdir(parents=True, exist_ok=True)
            atomic_write_json(folder / f"{state['finishedAt'].replace(':', '')}-{state['runId']}.json", state)
            runs = sorted(folder.glob("*.json"))
            for old in runs[:-30]:
                old.unlink(missing_ok=True)
        except Exception:
            LOG.exception("archive failed")


def _setup_logging() -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=512 * 1024, backupCount=2,
                                                       encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(handler)
        LOG.setLevel(logging.INFO)
    except Exception:
        pass


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="WeChat gateway post-update self-test")
    parser.add_argument("--force", action="store_true", help="run the full self-test now (trigger=manual)")
    parser.add_argument("--no-writes", action="store_true",
                        help="full run without the two filehelper writes and without the summary push")
    args = parser.parse_args(argv)
    _setup_logging()
    with run_lock() as locked:
        if not locked:
            LOG.info("another self-test run is active; exiting")
            result = {"decision": "busy"}
        else:
            try:
                result = SelfTest(no_writes=args.no_writes).run(force=args.force)
            except Exception as exc:
                LOG.exception("self-test crashed")
                result = {"decision": "error", "error": f"{type(exc).__name__}: {exc}"[:300]}
    if sys.stdout is not None:  # pythonw has no stdout
        try:
            print(json.dumps(result, ensure_ascii=False))
        except Exception:
            pass
    return 0 if result.get("decision") != "error" else 1


if __name__ == "__main__":
    sys.exit(main())
