#!/usr/bin/env python3
"""Gateway safety and admin layer for wechat-agent (wave 2, 2026-10-27).

Covers DESIGN.md section H:

* GW1  ``GET /v1/health`` - loggedIn, wxid, ownAccountMatch, writerReady,
       writesPaused, lane queue lengths, lastWrite, dbLagSeconds.
* GW2  write kill switch: ``POST /v1/admin/writes {paused, reason}`` (full key)
       plus the flag file ``state\\WRITES_PAUSED``.  While it exists every
       write is answered 423 by :meth:`AdminService.gate` (checked per call, so
       a pause is effective for the next request).  Text sends to
       ``filehelper`` stay allowed so alerts and command receipts can still
       reach the owner (``filehelperExemptWhenPaused``, default on).
* GW9  send quota (<= 20 per London day, filehelper excluded -> 429), group
       sends need a ``confirmation`` field (-> 400), readback ``seq`` fields
       (:func:`send_result_fields`) and a strict read-only re-check
       (:func:`send_readback`, ``GET /v1/messages/readback``).
* GW11 contact-write rate limiter (>= 8 s apart, <= 200 per London day -> 429)
       and the append-only audit log ``state\\agentx-audit.jsonl`` (ids and
       hashes only - never message text, remark or description values).
* GW12 ``GET /v1/ops?key=|batch=|since=`` - write ledger with before/after.
* GW13 persistent job queue (sqlite in ``state\\``): lanes send > pin >
       contact (remark/labels/phone), pause/resume/cancel, resumes after a
       restart without re-dispatching, auto-stop after 3 consecutive failures,
       sends always picked first.
* GW19 ``POST /v1/agent/heartbeat`` + watchdog: no Mac heartbeat for > 20 min
       between 08:00 and 23:00 Europe/London -> one warning line to
       filehelper (once per incident, repeat at most every 6 h, one recovery
       line).

Two halves:

* Resident (gateway process, stdlib only - never imports wechatauto or UI
  code): :class:`AdminService` with ``start()``/``stop()``, the route
  dispatcher :meth:`AdminService.handle` and the write hooks
  :meth:`AdminService.gate_http` / :meth:`AdminService.complete_http`.
* Per-call bridge operations (run inside ``bridge_worker`` with an opened
  ``WeChatDB``): :func:`db_probe` and :func:`send_readback`, both read-only.

All day boundaries and the watchdog window use Europe/London computed from
UTC with the UK rule (BST = last Sunday of March 01:00 UTC to last Sunday of
October 01:00 UTC), because the Windows venv has no tzdata and the Windows
clock runs on Beijing time.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path

LOG = logging.getLogger("wechat-gateway.agentx-admin")

MODULE_VERSION = "agentx-admin/1.1.0"
OWNER_WXID = "wxid_owner0000001"
FILEHELPER = "filehelper"

ID_RE = re.compile(r"[A-Za-z0-9_@.\-]{1,160}")
KEY_RE = re.compile(r"[A-Za-z0-9._:-]{16,200}")
BATCH_RE = re.compile(r"[A-Za-z0-9._:\-]{1,64}")
AGENT_RE = re.compile(r"[A-Za-z0-9._\-]{1,40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f  ]")

# Every write the gateway can perform, its queue lane and the request field
# naming its target.  ``None`` lane = not queueable (direct calls only).
KIND_LANE = {
    "send": "send",
    "pin": "pin",
    "mute": "pin",
    "remark": "contact",
    "labels": "contact",
    "phone": "contact",
    "labelCreate": "contact",
    "groupCreate": None,
    # 2026-12-03 agentx_social: direct calls only (never queued), own limits.
    "friendAdd": None,
    "groupInvite": None,
}
LANES = ("send", "pin", "contact")
LANE_RANK = {"send": 0, "pin": 1, "contact": 2}
# mute (GW24) is only ever executed on an explicit user command, so it is
# never accepted by the (automated) job queue.
QUEUEABLE_KINDS = ("send", "pin", "remark", "labels", "phone", "labelCreate")
# Kinds whose UI write is idempotent by content (the bridge pre-checks the
# current state), so an indeterminate attempt may be retried once.
CONTENT_IDEMPOTENT_KINDS = ("pin", "remark", "labels", "phone")
DEFAULT_CONTACT_WRITE_KINDS = ("remark", "labels", "phone", "labelCreate")
# D25 / GW10 (fix 2026-10-28): pins (and the user-command-only mute, same
# session-list lane) have their own daily budget and never take a contact-write
# slot or the 8 s contact interval.
PIN_CLASS_KINDS = ("pin", "mute")
# Reservation classes (budget pools) the gate may hold for one write.
RESERVATION_CLASSES = ("send", "contact", "pin")
# A mute command (GW24) must be a hand-typed filehelper command at most this old.
MUTE_COMMAND_MAX_AGE_SECONDS = 600

WRITE_PATHS = {
    "/v1/messages/text": ("send", "receiver"),
    "/v1/messages/file": ("send", "receiver"),
    "/v1/messages/image": ("send", "receiver"),
    "/v1/sessions/pin": ("pin", "chatId"),
    "/v1/sessions/mute": ("mute", "chatId"),
    "/v1/contacts/remark": ("remark", "username"),
    "/v1/contacts/labels": ("labels", "username"),
    "/v1/contacts/phone": ("phone", "username"),
    "/v1/labels": ("labelCreate", None),
    "/v1/groups": ("groupCreate", None),
    # target = the card's chat / the group id; the card and member
    # objects live in agentx_social's own ledger (state/social-ops.sqlite3).
    "/v1/contacts/friend-requests": ("friendAdd", None),
    "/v1/groups/invite": ("groupInvite", "groupId"),
}

FINAL_JOB_STATES = ("done", "failed", "unknown", "conflict", "rejected", "cancelled")
# A contact-write reservation that was never completed (caller crashed) stops
# blocking the next write after this long (gateway UI timeout is 150 s).
RESERVATION_STALE_SECONDS = 180
AUDIT_RESERVED_KEYS = frozenset({"seq", "ts", "event", "prev"})
AUDIT_FORBIDDEN_KEYS = frozenset({
    "text", "content", "contentBase64", "fileName", "remark", "description", "message", "body", "payload",
    "expectedRemark", "expectedDescription", "confirmation", "phone", "summary",
})

DEFAULTS = {
    "ownerWxid": OWNER_WXID,
    "sendDailyLimit": 20,
    "contactDailyLimit": 200,
    "contactMinIntervalSeconds": 8.0,
    "contactWriteKinds": list(DEFAULT_CONTACT_WRITE_KINDS),
    "pinDailyLimit": 120,
    "pinMinIntervalSeconds": 0.0,
    "probeStaleSeconds": 60,
    "filehelperExemptWhenPaused": True,
    "jobMaxAttempts": 2,
    "jobFailureStop": 3,
    "dbSampleSeconds": 120,
    "dbLagWarnSeconds": 300,
    "watchdogEnabled": True,
    "watchdogThresholdMinutes": 20,
    "watchdogWindowStartHour": 8,
    "watchdogWindowEndHour": 23,
    "watchdogRepeatHours": 6,
    "watchdogMaxAlertsPerIncident": 3,
    "watchdogCheckSeconds": 60,
    "watchdogArmedDays": 7,
}


# ---------------------------------------------------------------------------
# time (Europe/London without tzdata)
# ---------------------------------------------------------------------------

def _last_sunday(year: int, month: int) -> datetime:
    first_next = datetime(year + (month == 12), month % 12 + 1, 1)
    last = first_next - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - 6) % 7)


def london_offset_seconds(ts: float) -> int:
    """UTC offset of Europe/London at unix time ``ts`` (0 or 3600)."""
    moment = datetime.fromtimestamp(float(ts), timezone.utc)
    start = datetime.combine(_last_sunday(moment.year, 3).date(), dtime(1, 0), timezone.utc)
    end = datetime.combine(_last_sunday(moment.year, 10).date(), dtime(1, 0), timezone.utc)
    return 3600 if start <= moment < end else 0


def london_datetime(ts: float) -> datetime:
    return datetime.fromtimestamp(float(ts), timezone(timedelta(seconds=london_offset_seconds(ts))))


def london_day(ts: float) -> str:
    return london_datetime(ts).strftime("%Y-%m-%d")


def seconds_until_london_midnight(ts: float) -> float:
    local = london_datetime(ts)
    midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    # The offset at midnight may differ from now (DST night): convert via UTC.
    naive_mid = midnight.replace(tzinfo=None)
    guess = naive_mid.replace(tzinfo=timezone.utc).timestamp()
    target = guess - london_offset_seconds(guess - 3600)
    return max(1.0, target - float(ts))


def hhmm(ts: float) -> str:
    return london_datetime(ts).strftime("%H:%M")


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat()


def parse_since(value) -> float | None:
    """Epoch seconds/milliseconds or ISO-8601 -> epoch seconds."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    if re.fullmatch(r"\d{1,13}(?:\.\d+)?", text):
        number = float(text)
        return number / 1000.0 if number > 10_000_000_000 else number
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("since must be epoch seconds or ISO-8601") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def duration_text(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, rest = divmod(minutes, 60)
    return f"{hours} 小时" + (f" {rest} 分" if rest else "")


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def canonical_text(value: str) -> str:
    """Same canonical form as the gateway/bridge send path."""
    return str(value).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


def text_sha256(value: str) -> str:
    return hashlib.sha256(canonical_text(value).encode("utf-8", "strict")).hexdigest()


def short_hash(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _loads(value, default=None):
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def exact_id(value, field: str, *, required: bool = True) -> str | None:
    text = str(value or "").strip()
    if not text:
        if required:
            raise ValueError(f"{field} is required")
        return None
    if not ID_RE.fullmatch(text) or ".." in text:
        raise ValueError(f"{field} must be one exact wxid or chatroom id")
    return text


def _bounded_int(value, default: int, low: int, high: int, field: str = "value") -> int:
    if value in (None, ""):
        return default
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an integer") from exc
    if not low <= number <= high:
        raise ValueError(f"{field} must be between {low} and {high}")
    return number


def _flag(value) -> bool:
    return str(value or "").strip().casefold() in {"1", "true", "yes", "on"}


def default_home() -> Path:
    return Path(os.environ.get("WECHAT_GATEWAY_HOME", Path(__file__).resolve().parent.parent)).resolve()


def pause_flag_path(home: Path | str | None = None) -> Path:
    return Path(home or default_home()) / "state" / "WRITES_PAUSED"


def read_pause_flag(home: Path | str | None = None) -> dict:
    """State of the kill-switch flag file (any process may call this)."""
    path = pause_flag_path(home)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"paused": False}
    except OSError as exc:
        # Unreadable but present: fail closed.
        return {"paused": True, "reason": f"flag file unreadable ({type(exc).__name__})",
                "by": "flag-file"}
    data = _loads(raw.strip(), None)
    if not isinstance(data, dict):
        return {"paused": True, "reason": "flag file present", "by": "flag-file"}
    return {
        "paused": True,
        "reason": str(data.get("reason") or "flag file present")[:200],
        "at": data.get("at"),
        "by": str(data.get("by") or "flag-file")[:40],
        "auto": bool(data.get("auto")),
    }


def writes_block_reason(home: Path | str | None = None, kind: str = "send",
                        target: str | None = None, *, filehelper_exempt: bool = True) -> str | None:
    """Defense in depth for other processes (bridge_worker, file service).

    Returns a reason string when the kill switch blocks this write, else None.
    """
    state = read_pause_flag(home)
    if not state.get("paused"):
        return None
    if filehelper_exempt and kind == "send" and target == FILEHELPER:
        return None
    return "writes paused: " + str(state.get("reason") or "flag file present")


def send_result_fields(result) -> dict:
    """Top-level GW9 fields for a POST /v1/messages/text response.

    ``seq`` is the sort_seq of the verified own message (None when the send is
    not verified).  Works for fresh results (``verification.readback``) and
    replays (``detail.readback``).
    """
    if not isinstance(result, dict):
        return {}
    readback = None
    for holder in (result.get("verification"), result.get("detail"), result):
        if isinstance(holder, dict) and isinstance(holder.get("readback"), dict):
            readback = holder["readback"]
            break
    status = str(result.get("status") or "")
    out = {"seq": None, "verified": status == "verified"}
    if readback:
        seq = readback.get("sort_seq", readback.get("sortSeq", readback.get("seq")))
        try:
            out["seq"] = int(seq) if seq not in (None, "", 0) else None
        except (TypeError, ValueError):
            out["seq"] = None
        out["localId"] = readback.get("local_id", readback.get("localId"))
        out["serverId"] = readback.get("server_id", readback.get("serverId"))
        out["messageTime"] = readback.get("timestamp", readback.get("createTime"))
        out["messageShard"] = readback.get("messageShard")
    return out


# ---------------------------------------------------------------------------
# audit log (append-only JSONL, hash chained, ids and hashes only)
# ---------------------------------------------------------------------------

def _audit_clean(value, depth: int = 0):
    if isinstance(value, dict):
        if depth > 3:
            return "…"
        return {str(k): _audit_clean(v, depth + 1) for k, v in value.items()
                if str(k) not in AUDIT_FORBIDDEN_KEYS}
    if isinstance(value, (list, tuple)):
        return [_audit_clean(v, depth + 1) for v in list(value)[:20]]
    if isinstance(value, str):
        return value[:160]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:160]


class AuditLog:
    """``state\\agentx-audit.jsonl``: one JSON object per line.

    Each line carries ``seq`` and ``prev`` (first 16 hex of the previous
    line's sha256), so deletions or edits are detectable.  Keys that could
    carry message text or remark/description values are dropped.
    """

    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.Lock()
        self._seq = 0
        self._prev = ""
        self._load_tail()

    def _load_tail(self):
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return
        with open(self.path, "rb") as handle:
            handle.seek(max(0, size - 65536))
            lines = [line for line in handle.read().splitlines() if line.strip()]
        if not lines:
            return
        last = lines[-1]
        record = _loads(last.decode("utf-8", "replace"), {})
        self._seq = int(record.get("seq") or 0) if isinstance(record, dict) else 0
        self._prev = hashlib.sha256(last).hexdigest()[:16]

    def append(self, event: str, **fields) -> dict:
        with self._lock:
            self._seq += 1
            record = {"seq": self._seq, "ts": iso(self.clock()), "event": event}
            record.update({k: v for k, v in _audit_clean(fields).items()
                           if k not in AUDIT_RESERVED_KEYS})
            record["prev"] = self._prev
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            data = (line + "\n").encode("utf-8")
            with open(self.path, "ab") as handle:
                handle.write(data)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            self._prev = hashlib.sha256(line.encode("utf-8")).hexdigest()[:16]
            return record


def verify_audit_chain(path: Path) -> dict:
    """Recompute the chain; returns {lines, ok, firstBreak}."""
    prev = ""
    count = 0
    with open(path, "rb") as handle:
        for raw in handle:
            line = raw.rstrip(b"\r\n")
            if not line:
                continue
            count += 1
            record = _loads(line.decode("utf-8", "replace"), {})
            if not isinstance(record, dict) or record.get("prev") != prev:
                return {"lines": count, "ok": False, "firstBreak": count}
            prev = hashlib.sha256(line).hexdigest()[:16]
    return {"lines": count, "ok": True, "firstBreak": None}


# ---------------------------------------------------------------------------
# sqlite store (state\agentx-admin.sqlite3)
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
  k TEXT PRIMARY KEY, v TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reservations (
  key TEXT NOT NULL, class TEXT NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL,
  target_hash TEXT, status TEXT NOT NULL, created_ts REAL NOT NULL, completed_ts REAL,
  PRIMARY KEY (key, class));
CREATE INDEX IF NOT EXISTS reservations_day ON reservations(class, day, status);
CREATE TABLE IF NOT EXISTS ops (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, target TEXT NOT NULL, batch TEXT,
  job_id INTEGER, status TEXT NOT NULL, http_status INTEGER, verified INTEGER,
  changed INTEGER, dispatch_attempted INTEGER, before_json TEXT, after_json TEXT,
  seq INTEGER, text_sha256 TEXT, error TEXT, stage TEXT, role TEXT,
  attempts INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL, updated_ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ops_batch ON ops(batch, id);
CREATE INDEX IF NOT EXISTS ops_updated ON ops(updated_ts, id);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  key TEXT NOT NULL UNIQUE, exec_key TEXT NOT NULL, kind TEXT NOT NULL,
  lane TEXT NOT NULL, batch TEXT, target TEXT NOT NULL, payload_json TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  priority INTEGER NOT NULL DEFAULT 0, not_before REAL NOT NULL DEFAULT 0,
  http_status INTEGER, result_json TEXT, error TEXT, note TEXT,
  created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, updated_ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS jobs_pick ON jobs(status, lane, priority, id);
CREATE INDEX IF NOT EXISTS jobs_batch ON jobs(batch, id);
CREATE TABLE IF NOT EXISTS command_claims (
  seq TEXT PRIMARY KEY, key TEXT NOT NULL, chat TEXT NOT NULL, status TEXT NOT NULL,
  text_sha256 TEXT, created_ts REAL NOT NULL, updated_ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS heartbeats (
  agent TEXT PRIMARY KEY, last_ts REAL NOT NULL, first_ts REAL NOT NULL,
  count INTEGER NOT NULL DEFAULT 0, info_json TEXT, quiet_until REAL,
  retired INTEGER NOT NULL DEFAULT 0);
"""


class AdminStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        conn = sqlite3.connect(self.path, timeout=15)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def tx(self, immediate: bool = False):
        with self._lock:
            conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                try:
                    yield conn
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
            finally:
                conn.close()

    @staticmethod
    def kv_get(conn, key: str, default=None):
        row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return _loads(row["v"], default) if row else default

    @staticmethod
    def kv_set(conn, key: str, value):
        conn.execute(
            "INSERT INTO kv(k,v,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at",
            (key, _json(value), iso(time.time())),
        )


# ---------------------------------------------------------------------------
# outcome helpers
# ---------------------------------------------------------------------------

KNOWN_OUTCOMES = {"verified", "indeterminate", "failed_retryable", "pending", "conflict",
                  "rejected", "key_conflict",
                  # agentx_social (2026-12-03)
                  "requested", "needsOwnerApproval", "inviteRequiresConsent", "aborted_unsent",
                  "unsafe_state"}


def classify_outcome(status_code: int, result) -> str:
    result = result if isinstance(result, dict) else {}
    status = str(result.get("status") or "")
    if status in KNOWN_OUTCOMES:
        if status == "verified" and result.get("verified") is False:
            return "indeterminate"
        return status
    code = int(status_code or 0)
    if code == 423:
        return "blocked"
    if code == 429:
        return "limited"
    if code == 409:
        return "conflict"
    if 400 <= code < 500:
        return "rejected"
    if code == 202:
        return "pending"
    if code >= 500:
        attempted = _dispatch_attempted(result)
        return "failed_retryable" if attempted is False else "indeterminate"
    return "verified" if result.get("verified") else "indeterminate"


def _dispatch_attempted(result):
    if not isinstance(result, dict):
        return None
    if "dispatchAttempted" in result:
        return result.get("dispatchAttempted")
    for holder in ("detail", "bridge"):
        inner = result.get(holder)
        if isinstance(inner, dict):
            found = _dispatch_attempted(inner)
            if found is not None:
                return found
    return None


def touched_ui(outcome: str, result) -> bool | None:
    """Whether the native UI was (possibly) touched; False refunds budgets."""
    if outcome in {"rejected", "conflict", "key_conflict", "failed_retryable", "blocked", "limited"}:
        return False
    attempted = _dispatch_attempted(result)
    if attempted is False:
        return False
    if isinstance(result, dict) and result.get("precheck"):
        return False
    if outcome == "verified" and isinstance(result, dict) and result.get("changed") is False:
        return False
    return True


def before_after(kind: str, result) -> tuple:
    result = result if isinstance(result, dict) else {}
    if kind == "send":
        fields = send_result_fields(result)
        return None, {"seq": fields.get("seq"), "textSha256": result.get("body_sha256")}
    before, after = result.get("before"), result.get("after")
    if kind == "pin":
        before = {"pinned": before} if isinstance(before, bool) else before
        after = {"pinned": after} if isinstance(after, bool) else after
    elif kind == "mute":
        before = {"muted": before} if isinstance(before, bool) else before
        after = {"muted": after} if isinstance(after, bool) else after
    return (before if isinstance(before, (dict, list)) else None,
            after if isinstance(after, (dict, list)) else None)


def _error_of(result) -> tuple:
    if not isinstance(result, dict):
        return None, None
    error = result.get("error") or result.get("readbackError")
    stage = result.get("stage")
    for holder in (result.get("detail"), result.get("bridge")):
        if not isinstance(holder, dict):
            continue
        error = error or holder.get("error") or holder.get("readbackError")
        inner = holder.get("bridge") if isinstance(holder.get("bridge"), dict) else {}
        stage = stage or holder.get("stage") or inner.get("stage")
    return (str(error)[:300] if error else None), (str(stage)[:60] if stage else None)


# ---------------------------------------------------------------------------
# the resident service
# ---------------------------------------------------------------------------

class AdminService:
    """Everything of GW1/2/9/11/12/13/19 that lives in the gateway process.

    ``app`` is the gateway's ``GatewayState`` (attributes read with getattr so
    a fake works in tests): ``phase``, ``account``, ``allow_legacy_ui_writes``,
    ``worker_lock``, ``send_in_progress``, ``agentx_in_progress``,
    ``_keepalive_state``, ``send_text()``, ``agentx_write()``,
    ``agentx_op_status()``, ``outbound_status()``, ``_worker()``.

    Wiring (see docs/wiring-agentx_admin.json):

    * ``GatewayState.__init__``: ``self.admin = AdminService(self,
      home=RUNTIME_HOME, config=config)``
    * ``GatewayState.initialize_async``: ``self.admin.start()``;
      ``main()`` finally: ``app.admin.stop()``
    * ``Handler.do_GET`` / ``do_POST`` after authentication:
      ``routed = admin.handle(method, path, query, body, role)`` and return it
      when not None (this owns ``/v1/ops`` too).
    * ``Handler.do_POST`` before every write path: ``admin.gate_http(...)``;
      after it: ``admin.complete_http(...)``; for ``/v1/messages/text`` merge
      :func:`send_result_fields` into the response.
    """

    def __init__(self, app=None, *, home: Path | str | None = None, config: dict | None = None,
                 clock=None, sender=None, executors: dict | None = None, worker=None):
        self.app = app
        self.home = Path(home or default_home()).resolve()
        self.state_dir = self.home / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        base = config if config is not None else getattr(app, "config", None) or {}
        self.settings = self._settings(base)
        self.clock = clock or time.time
        self.store = AdminStore(self.state_dir / "agentx-admin.sqlite3")
        self.audit = AuditLog(self.state_dir / "agentx-audit.jsonl", clock=self.clock)
        self.flag_path = pause_flag_path(self.home)
        self.sender = sender or self._default_sender()
        self.executors = dict(self._default_executors())
        if executors:
            self.executors.update(executors)
        self.worker = worker or self._default_worker()
        self._gate_lock = threading.RLock()
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._db_sample: dict | None = None
        self._last_db_sample_ts = 0.0
        self._last_watchdog_ts = 0.0
        self._recover_interrupted_jobs()
        self._migrate_pin_class()
        self._migrate_job_account()

    def _migrate_job_account(self) -> None:
        """Record which logged-in account a queued job belongs to."""
        try:
            with self.store.tx(immediate=True) as db:
                cols = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
                if "account_wxid" not in cols:
                    db.execute("ALTER TABLE jobs ADD COLUMN account_wxid TEXT")
        except sqlite3.Error:
            LOG.exception("job account migration failed")

    def _migrate_pin_class(self) -> None:
        """Fix 2026-10-28: pins/mutes reserved under the contact budget move to their own class."""
        try:
            with self.store.tx(immediate=True) as db:
                moved = db.execute(
                    "UPDATE OR IGNORE reservations SET class='pin' WHERE class='contact' "
                    "AND kind IN ('pin','mute')").rowcount
            if moved:
                LOG.info("moved %s pin/mute reservation(s) out of the contact budget", moved)
        except sqlite3.Error:
            LOG.exception("pin reservation migration failed")

    # =========================================================================
    # GW24 user-command claims (a command seq triggers at most one write)
    # =========================================================================
    def claim_command(self, seq: str, key: str, chat: str, text_sha256: str | None = None):
        """Reserve a filehelper command seq for one idempotency key.

        Returns (True, None) or (False, reason).  The same key may re-claim
        (replay); any other key gets a refusal once the seq is claimed or used.
        """
        now = self.clock()
        with self._gate_lock, self.store.tx(immediate=True) as db:
            row = db.execute("SELECT key, chat, status FROM command_claims WHERE seq=?",
                             (seq,)).fetchone()
            if row is not None and row["key"] != key:
                return False, f"user command {seq} was already {row['status']} by another write"
            if row is not None and row["chat"] != chat:
                return False, "user command names a different chat"
            db.execute(
                "INSERT INTO command_claims(seq,key,chat,status,text_sha256,created_ts,updated_ts) "
                "VALUES(?,?,?,'claimed',?,?,?) ON CONFLICT(seq) DO UPDATE SET updated_ts=excluded.updated_ts",
                (seq, key, chat, text_sha256, now, now))
        self.audit.append("command_claimed", seq=seq[:40], key=str(key)[:80], target=chat)
        return True, None

    def finish_command(self, seq: str, key: str, *, used: bool) -> None:
        """used=True marks the seq spent; False (nothing dispatched) releases it."""
        now = self.clock()
        with self._gate_lock, self.store.tx(immediate=True) as db:
            if used:
                db.execute("UPDATE command_claims SET status='used', updated_ts=? WHERE seq=? AND key=?",
                           (now, seq, key))
            else:
                db.execute("DELETE FROM command_claims WHERE seq=? AND key=? AND status='claimed'",
                           (seq, key))
        self.audit.append("command_used" if used else "command_released", seq=seq[:40],
                          key=str(key)[:80])

    # -- configuration --------------------------------------------------------
    @staticmethod
    def _settings(config: dict) -> dict:
        settings = dict(DEFAULTS)
        overrides = config.get("agentxAdmin") if isinstance(config, dict) else None
        if isinstance(overrides, dict):
            for key, value in overrides.items():
                if key in DEFAULTS:
                    settings[key] = value
        if isinstance(config, dict) and config.get("ownerWxid"):
            settings["ownerWxid"] = config["ownerWxid"]
        # No owner named: the account logged in on this PC is the owner.
        settings["ownerConfigured"] = bool(
            (isinstance(config, dict) and config.get("ownerWxid"))
            or (isinstance(overrides, dict) and overrides.get("ownerWxid")))
        if not ID_RE.fullmatch(str(settings["ownerWxid"])):
            raise ValueError("agentxAdmin.ownerWxid must be one exact wxid")
        settings["contactWriteKinds"] = tuple(
            kind for kind in settings["contactWriteKinds"]
            if kind in KIND_LANE and kind not in PIN_CLASS_KINDS)
        for key in ("sendDailyLimit", "contactDailyLimit", "pinDailyLimit", "jobMaxAttempts",
                    "jobFailureStop",
                    "watchdogMaxAlertsPerIncident"):
            settings[key] = int(settings[key])
            if settings[key] < 1:
                raise ValueError(f"agentxAdmin.{key} must be >= 1")
        settings["contactMinIntervalSeconds"] = float(settings["contactMinIntervalSeconds"])
        settings["pinMinIntervalSeconds"] = max(0.0, float(settings["pinMinIntervalSeconds"]))
        settings["probeStaleSeconds"] = max(20.0, float(settings["probeStaleSeconds"]))
        return settings

    def _budget_for(self, kind: str, target) -> tuple | None:
        """(class, daily limit, min interval) of the budget a write takes, or None."""
        if kind == "send":
            if target == FILEHELPER:
                return None
            return "send", self.settings["sendDailyLimit"], 0.0
        if kind in PIN_CLASS_KINDS:
            return "pin", self.settings["pinDailyLimit"], self.settings["pinMinIntervalSeconds"]
        if kind in self.settings["contactWriteKinds"]:
            return ("contact", self.settings["contactDailyLimit"],
                    self.settings["contactMinIntervalSeconds"])
        return None

    # -- defaults bound to the gateway ---------------------------------------
    def _default_sender(self):
        app = self.app

        def send(text: str, key: str) -> dict:
            if app is None or not hasattr(app, "send_text"):
                raise RuntimeError("gateway send_text is not available")
            text = canonical_text(text)
            return app.send_text(FILEHELPER, text, key, expected_sha256=text_sha256(text))

        return send

    def _default_executors(self) -> dict:
        app = self.app
        out = {}
        if app is not None and hasattr(app, "send_text"):
            def send(payload: dict, key: str):
                text = canonical_text(payload["text"])
                result = app.send_text(payload["receiver"], text, key,
                                       expected_sha256=text_sha256(text))
                status = str(result.get("status") or "")
                code = 503 if status == "failed_retryable" else 202 if status == "pending" else 200
                result = dict(result)
                result.update(send_result_fields(result))
                return code, result
            out["send"] = send
        if app is not None and hasattr(app, "agentx_write"):
            for kind in ("pin", "remark"):
                out[kind] = (lambda op: lambda payload, key: app.agentx_write(op, payload, key))(kind)
        return out

    def _default_worker(self):
        app = self.app
        if app is None or not hasattr(app, "_worker"):
            return None

        def run(operation: str, payload: dict, timeout: int):
            return app._worker(operation, payload, timeout=timeout)

        return run

    def register_executor(self, kind: str, function) -> None:
        """Wire a further write kind (labels, phone, labelCreate) into the queue.

        ``function(payload: dict, idempotency_key: str) -> (http_status, result)``.
        """
        if kind not in KIND_LANE:
            raise ValueError(f"unknown write kind {kind!r}")
        self.executors[kind] = function

    # -- lifecycle --------------------------------------------------------------
    def start(self) -> None:
        """Start the job runner and the watchdog/DB-sampler threads."""
        if self._threads:
            return
        self._stop.clear()
        for name, target in (("AgentxJobRunner", self._runner_loop),
                             ("AgentxWatchdog", self._watch_loop)):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)
        self.audit.append("service_start", version=MODULE_VERSION)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        for thread in self._threads:
            thread.join(timeout)
        self._threads = []

    def _notify(self):
        with self._cond:
            self._cond.notify_all()

    # =========================================================================
    # GW2 kill switch
    # =========================================================================
    def writes_state(self) -> dict:
        state = read_pause_flag(self.home)
        state["flagFile"] = str(self.flag_path)
        state["filehelperExempt"] = bool(self.settings["filehelperExemptWhenPaused"])
        return state

    def set_writes_paused(self, paused, reason=None, *, by: str = "api", auto: bool = False) -> dict:
        if not isinstance(paused, bool):
            raise ValueError("paused must be JSON true or false")
        reason = "" if reason is None else str(reason)
        if len(reason) > 200 or CONTROL_RE.search(reason):
            raise ValueError("reason must be at most 200 characters without control characters")
        before = read_pause_flag(self.home)
        now = self.clock()
        if paused:
            record = {"paused": True, "reason": reason or "paused", "at": iso(now), "by": by,
                      "auto": bool(auto)}
            tmp = self.flag_path.with_name(self.flag_path.name + ".tmp")
            tmp.write_text(_json(record), encoding="utf-8")
            os.replace(tmp, self.flag_path)
        else:
            try:
                self.flag_path.unlink()
            except FileNotFoundError:
                pass
            with self.store.tx(immediate=True) as db:
                queue = self.store.kv_get(db, "queue_paused", None)
                if isinstance(queue, dict) and queue.get("auto"):
                    db.execute("DELETE FROM kv WHERE k='queue_paused'")
                self.store.kv_set(db, "consecutive_failures", 0)
        changed = bool(before.get("paused")) != paused
        self.audit.append("writes_paused" if paused else "writes_resumed", by=by, auto=auto,
                          reason=reason[:120], changed=changed)
        self._notify()
        return {**self.writes_state(), "changed": changed}

    # =========================================================================
    # owner / writer state
    # =========================================================================
    def probe_state(self) -> dict | None:
        """GW1: age of the gateway's last login/account probe (None when the app has none)."""
        app = self.app
        if app is None or not hasattr(app, "last_probe_at"):
            return None
        if getattr(app, "probe_expected", True) is False:
            return None  # the monitor is not running (unit tests)
        last = getattr(app, "last_probe_at", None)
        now = self.clock()
        age = None if not last else max(0.0, now - float(last))
        limit = float(self.settings["probeStaleSeconds"])
        return {
            "lastProbeAt": iso(last) if last else None,
            "ageSeconds": None if age is None else round(age, 1),
            "staleAfterSeconds": limit,
            "stale": age is None or age > limit,
            "ok": getattr(app, "last_probe_ok", None),
            "error": getattr(app, "last_probe_error", None),
            "lastProbeMs": getattr(app, "last_probe_ms", None),
        }

    def own_account_match(self):
        owner = self.settings["ownerWxid"]
        probe = self.probe_state()
        if probe is not None and probe["stale"]:
            return None  # account unknown: the probe is missing or too old
        account = getattr(self.app, "account", None)
        if not self.settings.get("ownerConfigured", True):
            # ownerWxid left empty: whoever is logged in on this PC owns the gateway.
            # A stale probe still freezes writes (above); so does an unknown account.
            if account:
                sample = self._db_sample or {}
                if sample.get("wxid") and sample.get("wxid") != account \
                        and self.clock() - float(sample.get("sampledTs") or 0) < 900:
                    return False
                return True
            return None
        if account and account != owner:
            return False
        sample = self._db_sample or {}
        if sample.get("wxid") and sample.get("wxid") != owner \
                and self.clock() - float(sample.get("sampledTs") or 0) < 900:
            return False
        if account == owner:
            return True
        return None

    def _writer_available(self) -> bool:
        if self.app is None:
            return True
        if getattr(self.app, "phase", "connected") != "connected":
            return False
        return bool(getattr(self.app, "allow_legacy_ui_writes", True))

    # =========================================================================
    # GW9 / GW11 gate
    # =========================================================================
    def gate(self, kind: str, target, key, body=None, *, role=None, batch=None,
             job_id=None):
        """Admission check for one write; idempotent per idempotency key.

        Returns None when the write may proceed (quota/rate slot reserved and
        the op recorded as pending), else ``(status, payload, headers)``:
        423 paused / owner mismatch, 429 quota / rate limit, 400 invalid.
        """
        body = body if isinstance(body, dict) else {}
        now = self.clock()
        if kind not in KIND_LANE:
            return self._block(400, kind, target, key, "unknown write kind", role=role)
        own = self.own_account_match()
        if own is not True:
            # GW1 (fix 2026-10-28): an unknown account (no probe yet, probe
            # failed) freezes writes exactly like a mismatch, filehelper included.
            return self._block(423, kind, target, key,
                               "logged-in account is not the owner; all writes are frozen"
                               if own is False else
                               "logged-in account is unknown (no fresh login probe); writes are frozen",
                               role=role, extra={"ownAccountMatch": own,
                                                 "blockedBy": "owner" if own is False else "ownerUnknown"})
        paused = read_pause_flag(self.home)
        exempt = (kind == "send" and target == FILEHELPER
                  and self.settings["filehelperExemptWhenPaused"])
        if paused.get("paused") and not exempt:
            return self._block(423, kind, target, key, "writes are paused", role=role,
                               extra={"writesPaused": True, "reason": paused.get("reason"),
                                      "pausedAt": paused.get("at"), "blockedBy": "writesPaused"})
        if not KEY_RE.fullmatch(str(key or "")):
            return self._block(400, kind, target, key,
                               "A 16 to 200 character Idempotency-Key is required", role=role)
        if target is not None:
            try:
                target = exact_id(target, "target")
            except ValueError as exc:
                return self._block(400, kind, target, key, str(exc), role=role)
        if kind == "send":
            if not target:
                return self._block(400, kind, target, key, "receiver is required", role=role)
            if target.endswith("@chatroom"):
                confirmation = body.get("confirmation")
                if not isinstance(confirmation, str) or not confirmation.strip() \
                        or len(confirmation) > 64 or CONTROL_RE.search(confirmation):
                    return self._block(400, kind, target, key,
                                       "group sends require a confirmation field (1-64 chars)",
                                       role=role)
        if kind == "mute":
            command = body.get("userCommandSeq")
            if command in (None, "") or not re.fullmatch(r"[A-Za-z0-9:._-]{1,40}", str(command)):
                return self._block(400, kind, target, key,
                                   "mute only runs on an explicit user command (userCommandSeq)",
                                   role=role)
        if batch is None:
            batch = body.get("batch")
        if batch is not None and not BATCH_RE.fullmatch(str(batch)):
            return self._block(400, kind, target, key, "batch must match [A-Za-z0-9._:-]{1,64}",
                               role=role)
        with self._gate_lock, self.store.tx(immediate=True) as db:
            limited = None
            budget = self._budget_for(kind, target)
            if budget is not None:
                klass, daily, interval = budget
                limited = self._reserve(db, key, klass, kind, target, now,
                                        daily=daily, interval=interval)
            if limited is None:
                text_hash = None
                if kind == "send" and isinstance(body.get("text"), str):
                    text_hash = text_sha256(body["text"])
                stamp = iso(now)
                db.execute(
                    "INSERT INTO ops(key,kind,target,batch,job_id,status,role,text_sha256,"
                    "created_at,updated_at,updated_ts) VALUES(?,?,?,?,?,'pending',?,?,?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET attempts=attempts+1, updated_at=excluded.updated_at, "
                    "updated_ts=excluded.updated_ts, batch=COALESCE(ops.batch, excluded.batch), "
                    "job_id=COALESCE(ops.job_id, excluded.job_id)",
                    (key, kind, target or kind, batch, job_id, role, text_hash, stamp, stamp, now),
                )
        if limited is not None:
            reason, retry = limited
            return self._block(429, kind, target, key, reason, role=role,
                               extra={"retryAfterSeconds": round(retry, 1), "blockedBy": "rateLimit"},
                               headers={"Retry-After": str(max(1, int(retry + 0.999)))})
        return None

    def _reserve(self, db, key, klass, kind, target, now, *, daily, interval):
        row = db.execute("SELECT status FROM reservations WHERE key=? AND class=?",
                         (key, klass)).fetchone()
        if row and row["status"] in ("reserved", "consumed"):
            return None
        day = london_day(now)
        used = db.execute(
            "SELECT COUNT(*) FROM reservations WHERE class=? AND day=? "
            "AND status IN ('reserved','consumed')", (klass, day)).fetchone()[0]
        if used >= daily:
            label = {"send": "send quota", "pin": "pin/mute limit"}.get(klass, "contact-write limit")
            return (f"daily {label} reached ({used}/{daily}, London day {day})",
                    seconds_until_london_midnight(now))
        if interval > 0:
            busy = db.execute(
                "SELECT COUNT(*) FROM reservations WHERE class=? AND status='reserved' "
                "AND created_ts > ?", (klass, now - RESERVATION_STALE_SECONDS)).fetchone()[0]
            if busy:
                return (f"another {'pin' if klass == 'pin' else 'contact'} write is still in progress",
                        interval)
            last = db.execute(
                "SELECT MAX(COALESCE(completed_ts, created_ts)) FROM reservations "
                "WHERE class=? AND status IN ('reserved','consumed')", (klass,)).fetchone()[0]
            if last is not None and now - float(last) < interval:
                return (f"{'pin' if klass == 'pin' else 'contact'} writes must be at least "
                        f"{interval:g} s apart", interval - (now - float(last)))
        db.execute(
            "INSERT INTO reservations(key,class,day,kind,target_hash,status,created_ts,completed_ts) "
            "VALUES(?,?,?,?,?,'reserved',?,NULL) ON CONFLICT(key,class) DO UPDATE SET "
            "status='reserved', day=excluded.day, created_ts=excluded.created_ts, completed_ts=NULL",
            (key, klass, day, kind, short_hash(target), now),
        )
        return None

    def _block(self, status, kind, target, key, message, *, role=None, extra=None, headers=None):
        payload = {"error": message, "status": "blocked" if status == 423 else
                   "limited" if status == 429 else "rejected",
                   "kind": kind, "verified": False, "dispatchAttempted": False}
        if extra:
            payload.update(extra)
        if target is not None and not ID_RE.fullmatch(str(target)):
            target = "sha:" + str(short_hash(str(target)))
        safe_key = str(key or "")
        if safe_key and not KEY_RE.fullmatch(safe_key):
            safe_key = "sha:" + str(short_hash(safe_key))
        self.audit.append("write_blocked", kind=kind, target=target, key=safe_key[:80],
                          httpStatus=status, error=message[:120], role=role,
                          blockedBy=(extra or {}).get("blockedBy"))
        return status, payload, headers or {}

    def complete(self, kind, target, key, status_code, result, *, role=None, batch=None,
                 job_id=None) -> dict:
        """Record the outcome of a gated write (ledger, budgets, audit)."""
        result = result if isinstance(result, dict) else {"result": result}
        now = self.clock()
        outcome = classify_outcome(status_code, result)
        touched = touched_ui(outcome, result)
        before, after = before_after(kind, result)
        error, stage = _error_of(result)
        fields = send_result_fields(result) if kind == "send" else {}
        verified = outcome == "verified"
        changed = result.get("changed")
        dispatch = _dispatch_attempted(result)
        replayed = result.get("replayed") is True
        # A replay re-reports an earlier attempt: nothing new was dispatched.
        refund = touched is False or replayed
        with self._gate_lock, self.store.tx(immediate=True) as db:
            for klass in RESERVATION_CLASSES:
                row = db.execute("SELECT status FROM reservations WHERE key=? AND class=?",
                                 (key, klass)).fetchone()
                if row is None or row["status"] != "reserved":
                    continue
                if refund:
                    db.execute("UPDATE reservations SET status='released', completed_ts=? "
                               "WHERE key=? AND class=?", (now, key, klass))
                else:
                    db.execute("UPDATE reservations SET status='consumed', completed_ts=? "
                               "WHERE key=? AND class=?", (now, key, klass))
            stamp = iso(now)
            db.execute(
                "INSERT INTO ops(key,kind,target,batch,job_id,status,role,created_at,updated_at,updated_ts) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO NOTHING",
                (key, kind, target or kind, batch, job_id, outcome, role, stamp, stamp, now),
            )
            db.execute(
                "UPDATE ops SET status=?, http_status=?, verified=?, changed=?, dispatch_attempted=?, "
                "before_json=COALESCE(?, before_json), after_json=COALESCE(?, after_json), "
                "seq=COALESCE(?, seq), text_sha256=COALESCE(text_sha256, ?), error=?, stage=?, "
                "updated_at=?, updated_ts=?, batch=COALESCE(batch, ?), job_id=COALESCE(job_id, ?) "
                "WHERE key=?",
                (outcome, int(status_code or 0), int(verified),
                 None if changed is None else int(bool(changed)),
                 None if dispatch is None else int(bool(dispatch)),
                 _json(before) if before is not None else None,
                 _json(after) if after is not None else None,
                 fields.get("seq"), result.get("body_sha256"), error, stage, stamp, now,
                 batch, job_id, key),
            )
            last = {"op": kind, "target": target, "status": outcome, "ok": verified,
                    "httpStatus": int(status_code or 0), "at": stamp, "key": key,
                    "replayed": replayed}
            self.store.kv_set(db, "last_write", last)
        self.audit.append(
            "write", kind=kind, target=target, key=str(key)[:80], batch=batch, jobId=job_id,
            role=role, status=outcome, httpStatus=int(status_code or 0), verified=verified,
            dispatchAttempted=dispatch, uiTouched=touched, replayed=replayed,
            msgSeq=fields.get("seq"), textSha256=result.get("body_sha256"),
            beforeHash=short_hash(before), afterHash=short_hash(after), stage=stage,
        )
        return {"outcome": outcome, "uiTouched": touched, "before": before, "after": after}

    # -- HTTP-level hooks for the existing write handlers -----------------------
    @staticmethod
    def _path_target(path: str, body: dict):
        kind, field = WRITE_PATHS[path]
        target = body.get(field) if field else None
        if target is not None and not isinstance(target, str):
            target = str(target)
        return kind, (target.strip() if isinstance(target, str) else target)

    def gate_http(self, path: str, body, idempotency_key, role=None):
        """Call in ``do_POST`` before an existing write handler runs.

        Returns None (proceed) or ``(status, payload, headers)`` to answer.
        Paths that are not writes return None.
        """
        if path not in WRITE_PATHS:
            return None
        body = body if isinstance(body, dict) else {}
        kind, target = self._path_target(path, body)
        return self.gate(kind, target, idempotency_key, body, role=role)

    def complete_http(self, path: str, body, idempotency_key, status_code, result, role=None):
        if path not in WRITE_PATHS or not KEY_RE.fullmatch(str(idempotency_key or "")):
            return None
        body = body if isinstance(body, dict) else {}
        kind, target = self._path_target(path, body)
        batch = body.get("batch") if BATCH_RE.fullmatch(str(body.get("batch") or "")) else None
        return self.complete(kind, target, idempotency_key, status_code, result, role=role,
                             batch=batch)

    # =========================================================================
    # GW12 ops ledger
    # =========================================================================
    @staticmethod
    def _op_view(row) -> dict:
        return {
            "id": row["id"], "idempotencyKey": row["key"], "kind": row["kind"],
            "operation": row["kind"], "target": row["target"], "batch": row["batch"],
            "jobId": row["job_id"], "status": row["status"], "httpStatus": row["http_status"],
            "verified": None if row["verified"] is None else bool(row["verified"]),
            "changed": None if row["changed"] is None else bool(row["changed"]),
            "dispatchAttempted": None if row["dispatch_attempted"] is None
            else bool(row["dispatch_attempted"]),
            "before": _loads(row["before_json"]), "after": _loads(row["after_json"]),
            "seq": row["seq"], "textSha256": row["text_sha256"], "error": row["error"],
            "stage": row["stage"], "role": row["role"], "attempts": row["attempts"],
            "createdAt": row["created_at"], "updatedAt": row["updated_at"],
        }

    def _refresh_pending_send(self, view: dict) -> dict:
        """Async sends finish outside complete(); pull their final state once."""
        if view.get("kind") != "send" or view.get("status") != "pending" or self.app is None:
            return view
        getter = getattr(self.app, "outbound_status", None)
        if getter is None:
            return view
        try:
            record = getter(view["idempotencyKey"])
        except Exception:
            return view
        if isinstance(record, dict) and record.get("status") not in (None, "pending"):
            code = 503 if record.get("status") == "failed_retryable" else 200
            self.complete("send", view["target"], view["idempotencyKey"], code, record,
                          role=view.get("role"))
            with self.store.tx() as db:
                row = db.execute("SELECT * FROM ops WHERE key=?",
                                 (view["idempotencyKey"],)).fetchone()
            return self._op_view(row) if row else view
        return view

    def ops(self, *, key=None, batch=None, since=None, after_id=None, limit=100) -> dict:
        limit = max(1, min(int(limit or 100), 500))
        if key:
            if not KEY_RE.fullmatch(str(key)):
                raise ValueError("A 16 to 200 character idempotency key is required")
            with self.store.tx() as db:
                row = db.execute("SELECT * FROM ops WHERE key=?", (key,)).fetchone()
            legacy = None
            getter = getattr(self.app, "agentx_op_status", None) if self.app is not None else None
            if getter is not None:
                try:
                    legacy = getter(key)
                except Exception:
                    legacy = None
            if row is None and legacy is None:
                outbound = getattr(self.app, "outbound_status", None) if self.app is not None else None
                if outbound is not None:
                    try:
                        legacy = outbound(key)
                    except Exception:
                        legacy = None
            if row is None and legacy is None:
                raise KeyError("Unknown idempotency key")
            view = self._refresh_pending_send(self._op_view(row)) if row is not None else {}
            merged = dict(legacy or {})
            if view.get("status") == "pending" and merged.get("status") not in (None, "pending"):
                view.pop("status")  # the archive already knows the final state
            merged.update({k: v for k, v in view.items() if v is not None or k not in merged})
            merged["ledger"] = "agentx-admin" if row is not None else "archive"
            return merged
        clauses, params = [], []
        if batch:
            if not BATCH_RE.fullmatch(str(batch)):
                raise ValueError("batch must match [A-Za-z0-9._:-]{1,64}")
            clauses.append("batch=?")
            params.append(str(batch))
        since_ts = parse_since(since)
        if since_ts is not None:
            clauses.append("updated_ts>=?")
            params.append(since_ts)
        if after_id not in (None, ""):
            clauses.append("id>?")
            params.append(_bounded_int(after_id, 0, 0, 2 ** 62, "afterId"))
        if not clauses:
            raise ValueError("one of key, batch or since is required")
        order = "id" if batch or after_id not in (None, "") else "updated_ts, id"
        with self.store.tx() as db:
            rows = db.execute(f"SELECT * FROM ops WHERE {' AND '.join(clauses)} "
                              f"ORDER BY {order} LIMIT ?", [*params, limit + 1]).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        data = [self._refresh_pending_send(self._op_view(row)) for row in rows]
        summary = {}
        for item in data:
            summary[item["status"]] = summary.get(item["status"], 0) + 1
        return {"data": data, "count": len(data), "more": more,
                "nextAfterId": data[-1]["id"] if data else None, "summary": summary}

    # =========================================================================
    # GW13 job queue
    # =========================================================================
    def _recover_interrupted_jobs(self) -> None:
        with self.store.tx(immediate=True) as db:
            changed = db.execute(
                "UPDATE jobs SET status='queued', note='resumed-after-restart', updated_ts=? "
                "WHERE status='running'", (self.clock(),)).rowcount
        if changed:
            self.audit.append("jobs_resumed_after_restart", count=changed)

    def _prepare_job(self, item, default_batch, header_key) -> dict:
        if not isinstance(item, dict):
            raise ValueError("each job must be an object")
        kind = str(item.get("kind") or "")
        if kind == "mute":
            raise ValueError("mute runs only on an explicit user command; "
                             "POST /v1/sessions/mute directly")
        if kind not in QUEUEABLE_KINDS:
            raise ValueError(f"kind must be one of {', '.join(QUEUEABLE_KINDS)}")
        if kind not in self.executors:
            raise ValueError(f"kind {kind} is not wired on this gateway yet")
        raw = item.get("payload")
        if raw is None:
            raw = {k: v for k, v in item.items()
                   if k not in ("kind", "batch", "idempotencyKey", "priority", "payload")}
        if not isinstance(raw, dict):
            raise ValueError("payload must be an object")
        if len(_json(raw)) > 8192:
            raise ValueError("payload is too large")
        if kind == "send":
            receiver = exact_id(raw.get("receiver"), "receiver")
            text = raw.get("text")
            if not isinstance(text, str) or not canonical_text(text) or len(canonical_text(text)) > 5000:
                raise ValueError("text must contain 1 to 5000 characters")
            payload = {"receiver": receiver, "text": canonical_text(text)}
            if receiver.endswith("@chatroom"):
                confirmation = raw.get("confirmation")
                if not isinstance(confirmation, str) or not confirmation.strip() or len(confirmation) > 64:
                    raise ValueError("group sends require a confirmation field (1-64 chars)")
                payload["confirmation"] = confirmation
            target = receiver
        elif kind == "pin":
            target = exact_id(raw.get("chatId"), "chatId")
            if not isinstance(raw.get("pinned"), bool):
                raise ValueError("pinned must be JSON true or false")
            payload = {"chatId": target, "pinned": raw["pinned"]}
        elif kind == "remark":
            target = exact_id(raw.get("username"), "username")
            if target.endswith("@chatroom"):
                raise ValueError("remark targets one contact, not a group")
            if not isinstance(raw.get("remark"), str) or len(raw["remark"]) > 100:
                raise ValueError("remark must be a string of at most 100 characters")
            payload = {"username": target, "remark": raw["remark"]}
            for name, limit in (("description", 500), ("expectedRemark", 100)):
                if raw.get(name) is not None:
                    if not isinstance(raw[name], str) or len(raw[name]) > limit:
                        raise ValueError(f"{name} must be a string of at most {limit} characters")
                    payload[name] = raw[name]
            if raw.get("allowMarkRead") is not None:
                if not isinstance(raw["allowMarkRead"], bool):
                    raise ValueError("allowMarkRead must be JSON true or false")
                payload["allowMarkRead"] = raw["allowMarkRead"]
        else:
            target = exact_id(raw.get("username") or raw.get("chatId") or kind, "target")
            payload = dict(raw)
        batch = item.get("batch", default_batch)
        if batch is not None and not BATCH_RE.fullmatch(str(batch)):
            raise ValueError("batch must match [A-Za-z0-9._:-]{1,64}")
        priority = _bounded_int(item.get("priority"), 0, -10, 10, "priority")
        canonical = _json({"kind": kind, "payload": payload, "batch": batch})
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        key = item.get("idempotencyKey") or header_key or f"job-{kind}-{digest[:40]}"
        if not KEY_RE.fullmatch(str(key)):
            raise ValueError("idempotencyKey must be 16 to 200 characters [A-Za-z0-9._:-]")
        return {"key": str(key), "kind": kind, "lane": KIND_LANE[kind], "batch": batch,
                "target": target, "payload": payload, "sha": digest, "priority": priority}

    def submit_jobs(self, body: dict, header_key=None, role=None):
        body = body if isinstance(body, dict) else {}
        items = body.get("jobs") if "jobs" in body else [body]
        if not isinstance(items, list) or not 1 <= len(items) <= 500:
            raise ValueError("jobs must contain 1 to 500 entries")
        default_batch = body.get("batch") if "jobs" in body else None
        prepared = []
        for index, item in enumerate(items):
            try:
                prepared.append(self._prepare_job(item, default_batch,
                                                  header_key if len(items) == 1 else None))
            except ValueError as exc:
                raise ValueError(f"job {index}: {exc}") from exc
        if not getattr(self.app, "allow_legacy_ui_writes", True):
            # A job stored now would go out by itself once the owner turns writes on.
            return 503, {"error": "Native UI writes are disabled (allowLegacyUiWrites=false); nothing was "
                                  "queued now, jobs queued earlier are kept (see GET /v1/jobs)",
                         "status": "failed_retryable", "stage": "backend_gate",
                         "dispatchAttempted": False}
        now = self.clock()
        out, created, conflicts = [], 0, 0
        with self.store.tx(immediate=True) as db:
            for job in prepared:
                row = db.execute("SELECT * FROM jobs WHERE key=?", (job["key"],)).fetchone()
                if row is not None:
                    if row["payload_sha256"] != job["sha"]:
                        conflicts += 1
                        out.append({"idempotencyKey": job["key"], "status": "key_conflict",
                                    "error": "Idempotency key already used for a different job"})
                    else:
                        out.append({**self._job_view(row), "created": False})
                    continue
                account = getattr(self.app, "account", None) or None
                cursor = db.execute(
                    "INSERT INTO jobs(key,exec_key,kind,lane,batch,target,payload_json,payload_sha256,"
                    "status,priority,created_at,updated_ts,account_wxid) VALUES(?,?,?,?,?,?,?,?,'queued',?,?,?,?)",
                    (job["key"], job["key"], job["kind"], job["lane"], job["batch"], job["target"],
                     _json(job["payload"]), job["sha"], job["priority"], iso(now), now, account),
                )
                created += 1
                new = db.execute("SELECT * FROM jobs WHERE id=?", (cursor.lastrowid,)).fetchone()
                out.append({**self._job_view(new), "created": True})
        self.audit.append("jobs_submitted", count=len(prepared), created=created,
                          conflicts=conflicts, role=role,
                          batches=sorted({str(j["batch"]) for j in prepared if j["batch"]})[:5],
                          kinds=sorted({j["kind"] for j in prepared}))
        self._notify()
        status = 409 if conflicts and not created and len(prepared) == conflicts else 202
        return status, {"jobs": out, "created": created, "conflicts": conflicts,
                        "lanes": self.lane_lengths()}

    @staticmethod
    def _job_view(row) -> dict:
        payload = _loads(row["payload_json"], {}) or {}
        safe = {k: v for k, v in payload.items() if k not in ("text", "confirmation")}
        if row["kind"] == "send":
            safe["textSha256"] = payload.get("textSha256") or (
                text_sha256(payload["text"]) if isinstance(payload.get("text"), str) else None)
        if row["kind"] == "remark":
            for name in ("remark", "description", "expectedRemark"):
                if name in safe:
                    safe[name + "Sha"] = short_hash(safe.pop(name))
        result = _loads(row["result_json"], None)
        return {
            "id": row["id"], "idempotencyKey": row["key"], "execKey": row["exec_key"],
            "kind": row["kind"], "lane": row["lane"], "batch": row["batch"],
            "target": row["target"], "status": row["status"], "attempts": row["attempts"],
            "priority": row["priority"], "httpStatus": row["http_status"], "error": row["error"],
            "note": row["note"], "payload": safe, "result": result,
            "createdAt": row["created_at"], "startedAt": row["started_at"],
            "finishedAt": row["finished_at"],
        }

    def lane_lengths(self) -> dict:
        lanes = {lane: {"queued": 0, "running": 0} for lane in LANES}
        with self.store.tx() as db:
            for row in db.execute("SELECT lane, status, COUNT(*) AS n FROM jobs "
                                  "WHERE status IN ('queued','running') GROUP BY lane, status"):
                lanes.setdefault(row["lane"], {"queued": 0, "running": 0})[row["status"]] = row["n"]
        return lanes

    def queue_state(self) -> dict:
        with self.store.tx() as db:
            paused = self.store.kv_get(db, "queue_paused", None)
            lanes = self.store.kv_get(db, "paused_lanes", []) or []
            batches = self.store.kv_get(db, "paused_batches", []) or []
            failures = int(self.store.kv_get(db, "consecutive_failures", 0) or 0)
        return {"paused": bool(paused), "autoStopped": bool(isinstance(paused, dict) and paused.get("auto")),
                "reason": (paused or {}).get("reason") if isinstance(paused, dict) else None,
                "pausedAt": (paused or {}).get("at") if isinstance(paused, dict) else None,
                "pausedLanes": lanes, "pausedBatches": batches, "consecutiveFailures": failures}

    def jobs(self, *, job_id=None, batch=None, status=None, lane=None, after_id=None,
             limit=100) -> dict:
        limit = max(1, min(int(limit or 100), 500))
        clauses, params = [], []
        if job_id not in (None, ""):
            clauses.append("id=?")
            params.append(_bounded_int(job_id, 0, 1, 2 ** 62, "id"))
        if batch:
            if not BATCH_RE.fullmatch(str(batch)):
                raise ValueError("batch must match [A-Za-z0-9._:-]{1,64}")
            clauses.append("batch=?")
            params.append(str(batch))
        if status:
            wanted = [s for s in str(status).split(",") if s]
            if any(s not in ("queued", "running", *FINAL_JOB_STATES) for s in wanted):
                raise ValueError("unknown job status")
            clauses.append("status IN (" + ",".join("?" * len(wanted)) + ")")
            params.extend(wanted)
        if lane:
            if lane not in LANES:
                raise ValueError("lane must be send, pin or contact")
            clauses.append("lane=?")
            params.append(lane)
        if after_id not in (None, ""):
            clauses.append("id>?")
            params.append(_bounded_int(after_id, 0, 0, 2 ** 62, "afterId"))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.store.tx() as db:
            rows = db.execute(f"SELECT * FROM jobs{where} ORDER BY id LIMIT ?",
                              [*params, limit + 1]).fetchall()
            counts = {row["status"]: row["n"] for row in db.execute(
                f"SELECT status, COUNT(*) AS n FROM jobs{where} GROUP BY status", params)}
        more = len(rows) > limit
        data = [self._job_view(row) for row in rows[:limit]]
        if job_id not in (None, "") and not data:
            raise KeyError("Unknown job id")
        return {"data": data, "count": len(data), "more": more,
                "nextAfterId": data[-1]["id"] if data else None, "statusCounts": counts,
                "lanes": self.lane_lengths(), "queue": self.queue_state()}

    def control_jobs(self, body: dict, role=None) -> dict:
        body = body if isinstance(body, dict) else {}
        action = body.get("action")
        if action not in ("pause", "resume", "cancel"):
            raise ValueError("action must be pause, resume or cancel")
        scope = body.get("scope") or ("job" if body.get("id") is not None else
                                      "batch" if body.get("batch") else
                                      "lane" if body.get("lane") else "all")
        if scope not in ("all", "lane", "batch", "job"):
            raise ValueError("scope must be all, lane, batch or job")
        reason = str(body.get("reason") or "")[:200]
        now = self.clock()
        affected = 0
        with self.store.tx(immediate=True) as db:
            if scope == "lane":
                lane = body.get("lane")
                if lane not in LANES:
                    raise ValueError("lane must be send, pin or contact")
            if scope == "batch" and not BATCH_RE.fullmatch(str(body.get("batch") or "")):
                raise ValueError("batch must match [A-Za-z0-9._:-]{1,64}")
            if action in ("pause", "resume"):
                if scope == "job":
                    raise ValueError("pause/resume apply to all, a lane or a batch")
                if scope == "all":
                    if action == "pause":
                        self.store.kv_set(db, "queue_paused", {"reason": reason or "paused",
                                                               "at": iso(now), "by": role,
                                                               "auto": False})
                    else:
                        db.execute("DELETE FROM kv WHERE k='queue_paused'")
                        self.store.kv_set(db, "consecutive_failures", 0)
                    affected = 1
                else:
                    name = "paused_lanes" if scope == "lane" else "paused_batches"
                    value = body.get("lane") if scope == "lane" else str(body.get("batch"))
                    current = list(self.store.kv_get(db, name, []) or [])
                    if action == "pause" and value not in current:
                        current.append(value)
                        affected = 1
                    elif action == "resume" and value in current:
                        current.remove(value)
                        affected = 1
                    self.store.kv_set(db, name, current)
            else:
                clauses, params = ["status='queued'"], []
                if scope == "job":
                    clauses.append("id=?")
                    params.append(_bounded_int(body.get("id"), 0, 1, 2 ** 62, "id"))
                elif scope == "lane":
                    clauses.append("lane=?")
                    params.append(body["lane"])
                elif scope == "batch":
                    clauses.append("batch=?")
                    params.append(str(body["batch"]))
                rows = db.execute(f"SELECT id, kind, payload_json FROM jobs WHERE "
                                  f"{' AND '.join(clauses)}", params).fetchall()
                for row in rows:
                    db.execute("UPDATE jobs SET status='cancelled', finished_at=?, updated_ts=?, "
                               "note=?, payload_json=? WHERE id=? AND status='queued'",
                               (iso(now), now, ("cancelled: " + reason)[:200] if reason else "cancelled",
                                self._scrubbed_payload(row["kind"], row["payload_json"]), row["id"]))
                affected = len(rows)
        self.audit.append("jobs_control", action=action, scope=scope, affected=affected, role=role,
                          lane=body.get("lane"), batch=body.get("batch"), jobId=body.get("id"))
        self._notify()
        return {"action": action, "scope": scope, "affected": affected,
                "queue": self.queue_state(), "lanes": self.lane_lengths()}

    @staticmethod
    def _scrubbed_payload(kind: str, payload_json: str) -> str:
        payload = _loads(payload_json, {}) or {}
        if kind == "send" and isinstance(payload.get("text"), str):
            payload["textSha256"] = text_sha256(payload.pop("text"))
            payload.pop("confirmation", None)
        return _json(payload)

    # -- runner --------------------------------------------------------------------
    def _runner_loop(self):
        while not self._stop.is_set():
            try:
                wait = self.run_pending_once()
            except Exception:
                LOG.exception("agentx job runner tick failed")
                wait = 5.0
            with self._cond:
                if self._stop.is_set():
                    break
                self._cond.wait(timeout=max(0.2, min(wait, 30.0)))

    def _peek_limit(self, job) -> float:
        """Seconds until the job's budget allows it (0 = now, -1 = never today)."""
        now = self.clock()
        kind, target, key = job["kind"], job["target"], job["exec_key"]
        budget = self._budget_for(kind, target)
        if budget is None:
            return 0.0
        klass, daily, interval = budget
        with self.store.tx() as db:
            row = db.execute("SELECT status FROM reservations WHERE key=? AND class=?",
                             (key, klass)).fetchone()
            if row and row["status"] in ("reserved", "consumed"):
                return 0.0
            used = db.execute("SELECT COUNT(*) FROM reservations WHERE class=? AND day=? "
                              "AND status IN ('reserved','consumed')",
                              (klass, london_day(now))).fetchone()[0]
            if used >= daily:
                return -1.0
            if interval > 0:
                busy = db.execute("SELECT COUNT(*) FROM reservations WHERE class=? AND "
                                  "status='reserved' AND created_ts > ?",
                                  (klass, now - RESERVATION_STALE_SECONDS)).fetchone()[0]
                if busy:
                    return interval
                last = db.execute("SELECT MAX(COALESCE(completed_ts, created_ts)) FROM reservations "
                                  "WHERE class=? AND status IN ('reserved','consumed')",
                                  (klass,)).fetchone()[0]
                if last is not None and now - float(last) < interval:
                    return interval - (now - float(last))
        return 0.0

    def run_pending_once(self) -> float:
        """Run at most one queued job.  Returns seconds until the next useful tick."""
        queue = self.queue_state()
        if queue["paused"]:
            return 30.0
        if self.own_account_match() is False or not self._writer_available():
            return 15.0
        direct_send = getattr(self.app, "send_in_progress", None) if self.app is not None else None
        if direct_send is not None and direct_send.is_set():
            return 1.0  # a direct POST /v1/messages/text goes first
        paused = read_pause_flag(self.home).get("paused")
        now = self.clock()
        with self.store.tx() as db:
            rows = db.execute(
                "SELECT * FROM jobs WHERE status='queued' AND not_before<=? "
                "ORDER BY CASE lane WHEN 'send' THEN 0 WHEN 'pin' THEN 1 ELSE 2 END, "
                "priority DESC, id LIMIT 50", (now,)).fetchall()
            later = db.execute("SELECT MIN(not_before) FROM jobs WHERE status='queued' "
                               "AND not_before>?", (now,)).fetchone()[0]
        wait = 30.0 if later is None else max(0.2, float(later) - now)
        for row in rows:
            job = dict(row)
            if job["lane"] in queue["pausedLanes"] or (job["batch"] and job["batch"] in queue["pausedBatches"]):
                continue
            if paused and not (job["kind"] == "send" and job["target"] == FILEHELPER
                               and self.settings["filehelperExemptWhenPaused"]):
                wait = min(wait, 5.0)  # resume via the API notifies at once
                continue
            if not self._job_account_ok(job):
                continue
            delay = self._peek_limit(job)
            if delay < 0:
                self._finish_job(job, "rejected", 429, {"error": "daily send quota exhausted"},
                                 counts_as_failure=False)
                return 0.2
            if delay > 0:
                wait = min(wait, delay)
                continue
            self._run_job(job)
            return 0.2
        return wait

    def _job_account_ok(self, job: dict) -> bool:
        """With ownerWxid empty, a queued job runs only as the account that queued it.

        Jobs stored before this column existed have no account.  They stay
        queued until cancelled, so an upgrade cannot send them as whoever is
        logged in now.  A configured ownerWxid already pins the account.
        """
        if self.settings.get("ownerConfigured", True):
            return True
        recorded = job.get("account_wxid")
        current = getattr(self.app, "account", None)
        if not recorded or not current or recorded != current:
            note = "held: queued before the account was recorded" if not recorded else (
                "held: logged-in account differs from the account that queued this job")
            if job.get("note") != note:
                with self.store.tx(immediate=True) as db:
                    db.execute("UPDATE jobs SET note=?, updated_ts=? WHERE id=? AND status='queued'",
                               (note, self.clock(), job["id"]))
            return False
        return True

    def _run_job(self, job: dict) -> str:
        now = self.clock()
        attempts = int(job["attempts"]) + 1
        with self.store.tx(immediate=True) as db:
            claimed = db.execute(
                "UPDATE jobs SET status='running', attempts=?, started_at=?, updated_ts=? "
                "WHERE id=? AND status='queued'", (attempts, iso(now), now, job["id"])).rowcount
        if not claimed:
            return "skipped"
        payload = _loads(job["payload_json"], {}) or {}
        key = job["exec_key"]
        decision = self.gate(job["kind"], job["target"], key, payload, role="queue",
                             batch=job["batch"], job_id=job["id"])
        if decision is not None:
            status, body, _ = decision
            if status == 423:
                return self._requeue(job, attempts - 1, 2.0, "blocked: " + str(body.get("error")))
            if status == 429:
                if job["kind"] == "send" and "quota" in str(body.get("error")):
                    return self._finish_job(job, "rejected", 429, body, counts_as_failure=False)
                return self._requeue(job, attempts - 1, float(body.get("retryAfterSeconds") or 8),
                                     "rate-limited")
            return self._finish_job(job, "rejected", status, body, counts_as_failure=False)
        if not self._job_account_ok(job):
            # The logged-in account changed between the queue check and now.
            return self._requeue(job, attempts - 1, 2.0, "held: logged-in account changed")
        executor = self.executors.get(job["kind"])
        try:
            if executor is None:
                raise ValueError(f"kind {job['kind']} is not wired")
            exec_payload = {k: v for k, v in payload.items() if k != "confirmation"} \
                if job["kind"] == "send" else payload
            code, result = executor(exec_payload, key)
        except ValueError as exc:
            code, result = 400, {"error": str(exc), "status": "rejected", "dispatchAttempted": False}
        except Exception as exc:
            LOG.exception("agentx job %s failed", job["id"])
            code, result = 503, {"error": f"{type(exc).__name__}: {exc}", "status": "indeterminate",
                                 "dispatchAttempted": None}
        result = result if isinstance(result, dict) else {"result": result}
        info = self.complete(job["kind"], job["target"], key, code, result, role="queue",
                             batch=job["batch"], job_id=job["id"])
        outcome = info["outcome"]
        summary = {"outcome": outcome, "verified": outcome == "verified",
                   "before": info["before"], "after": info["after"],
                   "error": _error_of(result)[0], "stage": _error_of(result)[1]}
        if job["kind"] == "send":
            summary["seq"] = send_result_fields(result).get("seq")
        max_attempts = self.settings["jobMaxAttempts"]
        if outcome == "verified":
            return self._finish_job(job, "done", code, summary, success=True)
        if outcome == "conflict":
            before = result.get("before") if isinstance(result.get("before"), dict) else {}
            if attempts > 1 and job["kind"] == "remark" and before.get("remark") == payload.get("remark") \
                    and ("description" not in payload or before.get("description") == payload["description"]):
                summary["note"] = "already applied by an earlier attempt"
                return self._finish_job(job, "done", code, summary, success=True)
            return self._finish_job(job, "conflict", code, summary, counts_as_failure=False)
        if outcome in ("rejected", "key_conflict"):
            return self._finish_job(job, "rejected", code, summary, counts_as_failure=False)
        if outcome == "blocked":
            return self._requeue(job, attempts - 1, 2.0, "blocked")
        if outcome == "limited":
            return self._requeue(job, attempts - 1,
                                 float(result.get("retryAfterSeconds") or 8), "rate-limited")
        if outcome == "failed_retryable" and attempts < max_attempts:
            return self._requeue(job, attempts, 5.0, "retry after failed_retryable")
        if outcome == "indeterminate" and job["kind"] in CONTENT_IDEMPOTENT_KINDS \
                and attempts < max_attempts:
            return self._requeue(job, attempts, 5.0, "retry after indeterminate",
                                 exec_key=f"{job['key']}:r{attempts + 1}"[:200])
        final = "failed" if outcome == "failed_retryable" else "unknown"
        return self._finish_job(job, final, code, summary, counts_as_failure=True)

    def _requeue(self, job, attempts, delay, note, exec_key=None) -> str:
        now = self.clock()
        with self.store.tx(immediate=True) as db:
            db.execute("UPDATE jobs SET status='queued', attempts=?, not_before=?, note=?, "
                       "exec_key=COALESCE(?, exec_key), updated_ts=? WHERE id=?",
                       (max(0, attempts), now + max(0.0, delay), note[:200], exec_key, now, job["id"]))
        self._notify()
        return "queued"

    def _finish_job(self, job, status, code, summary, *, success=False,
                    counts_as_failure=False) -> str:
        now = self.clock()
        error = summary.get("error") if isinstance(summary, dict) else None
        failures = None
        with self.store.tx(immediate=True) as db:
            db.execute(
                "UPDATE jobs SET status=?, http_status=?, result_json=?, error=?, finished_at=?, "
                "updated_ts=?, payload_json=? WHERE id=?",
                (status, code, _json(summary), (str(error)[:300] if error else None), iso(now), now,
                 self._scrubbed_payload(job["kind"], job["payload_json"]), job["id"]))
            if success:
                self.store.kv_set(db, "consecutive_failures", 0)
            elif counts_as_failure:
                failures = int(self.store.kv_get(db, "consecutive_failures", 0) or 0) + 1
                self.store.kv_set(db, "consecutive_failures", failures)
        self.audit.append("job_finished", jobId=job["id"], kind=job["kind"], lane=job["lane"],
                          batch=job["batch"], status=status, httpStatus=code,
                          consecutiveFailures=failures)
        if failures is not None and failures >= self.settings["jobFailureStop"]:
            self.auto_stop(f"{failures} consecutive job failures (last {job['kind']} job {job['id']})",
                           last_kind=job["kind"], count=failures)
        return status

    def auto_stop(self, reason: str, *, last_kind: str = "", count: int = 0) -> None:
        now = self.clock()
        with self.store.tx(immediate=True) as db:
            self.store.kv_set(db, "queue_paused", {"reason": "auto: " + reason, "at": iso(now),
                                                   "by": "auto", "auto": True})
        self.set_writes_paused(True, "auto: " + reason, by="auto", auto=True)
        self.audit.append("queue_auto_stop", reason=reason)
        text = (f"⚠️微信助理：写队列连续 {count or self.settings['jobFailureStop']} 次失败，"
                f"已暂停全部写入（最后一条：{last_kind or '写'}）。\n回：/继续写")
        self.alert("queue-autostop", text, opened_ts=now)

    # =========================================================================
    # alerts (filehelper, rate limited per incident)
    # =========================================================================
    def alert(self, name: str, text: str, *, opened_ts: float | None = None, suffix: str = "1") -> bool:
        if not text or text[0] in "/／":
            raise ValueError("alert lines must not start with a slash")
        token = re.sub(r"[^A-Za-z0-9._:-]", "-", name)[:60]
        key = f"agentx-alert-{token}-{int(opened_ts or self.clock())}-{suffix}"[:200]
        decision = self.gate("send", FILEHELPER, key, {"text": text}, role="alert")
        if decision is not None:
            self.audit.append("alert_blocked", name=name, httpStatus=decision[0])
            return False
        try:
            result = self.sender(text, key)
        except Exception as exc:
            result = {"status": "failed_retryable", "error": f"{type(exc).__name__}: {exc}",
                      "dispatchAttempted": False}
        result = result if isinstance(result, dict) else {"result": result}
        status = str(result.get("status") or "")
        code = 503 if status == "failed_retryable" else 202 if status == "pending" else 200
        self.complete("send", FILEHELPER, key, code, result, role="alert")
        sent = status in ("verified", "indeterminate", "pending")
        self.audit.append("alert", name=name, sent=sent, status=status, textSha256=text_sha256(text))
        return sent

    # =========================================================================
    # GW19 heartbeat + watchdog
    # =========================================================================
    def heartbeat(self, body: dict, role=None) -> dict:
        body = body if isinstance(body, dict) else {}
        agent = str(body.get("agent") or "mac")
        if not AGENT_RE.fullmatch(agent):
            raise ValueError("agent must match [A-Za-z0-9._-]{1,40}")
        info = {}
        for name in ("host", "version", "note", "state"):
            if isinstance(body.get(name), str):
                info[name] = body[name][:80]
        if isinstance(body.get("pid"), int):
            info["pid"] = body["pid"]
        tasks = body.get("tasks")
        if isinstance(tasks, dict):
            info["tasks"] = {str(k)[:40]: (v if isinstance(v, (int, float, bool)) else str(v)[:80])
                             for k, v in list(tasks.items())[:20]}
        quiet = body.get("quietMinutes")
        now = self.clock()
        quiet_until = None
        if quiet not in (None, 0, ""):
            minutes = _bounded_int(quiet, 0, 0, 7 * 24 * 60, "quietMinutes")
            quiet_until = now + minutes * 60 if minutes else None
        retire = body.get("retire") is True
        with self.store.tx(immediate=True) as db:
            db.execute(
                "INSERT INTO heartbeats(agent,last_ts,first_ts,count,info_json,quiet_until,retired) "
                "VALUES(?,?,?,1,?,?,?) ON CONFLICT(agent) DO UPDATE SET last_ts=excluded.last_ts, "
                "count=heartbeats.count+1, info_json=excluded.info_json, "
                "quiet_until=excluded.quiet_until, retired=excluded.retired",
                (agent, now, now, _json(info), quiet_until, int(retire)))
            incidents = self.store.kv_get(db, "incidents", {}) or {}
        name = f"heartbeat:{agent}"
        incident = incidents.get(name)
        recovered = False
        if isinstance(incident, dict) and not incident.get("closedTs"):
            recovered = True
            incident["closedTs"] = now
            if int(incident.get("alerts") or 0) > 0:
                incident["pendingRecovery"] = True
            self._save_incident(name, incident)
            self.audit.append("heartbeat_recovered", agent=agent,
                              downSeconds=round(now - float(incident.get("lastSeenTs") or now)),
                              alerts=incident.get("alerts"))
            # The recovery line is sent by the watchdog thread (next 15 s
            # tick), so this request does not wait for a native UI send.
            self._last_watchdog_ts = 0.0
        return {"ok": True, "agent": agent, "receivedAt": iso(now), "recovered": recovered,
                "watchdog": self.watchdog_state()}

    def _save_incident(self, name: str, incident: dict | None):
        with self.store.tx(immediate=True) as db:
            incidents = self.store.kv_get(db, "incidents", {}) or {}
            if incident is None:
                incidents.pop(name, None)
            else:
                incidents[name] = incident
            self.store.kv_set(db, "incidents", incidents)

    def _in_window(self, ts: float) -> bool:
        local = london_datetime(ts)
        return self.settings["watchdogWindowStartHour"] <= local.hour < self.settings["watchdogWindowEndHour"]

    @staticmethod
    def _who(agent: str) -> str:
        return "Mac 端" if agent == "mac" else f"Mac 端（{agent}）"

    def _flush_recoveries(self, now: float):
        with self.store.tx() as db:
            incidents = self.store.kv_get(db, "incidents", {}) or {}
        for name, incident in incidents.items():
            if not isinstance(incident, dict) or not incident.get("closedTs"):
                continue
            if not incident.get("pendingRecovery"):
                self._save_incident(name, None)
                continue
            closed_ts = float(incident["closedTs"])
            # Drop stale recovery notices older than 12h so unreachable filehelper never loops forever.
            if now - closed_ts > 43200.0:
                self.audit.append("heartbeat_recovery_expired", name=name, ageSeconds=round(now - closed_ts))
                self._save_incident(name, None)
                continue
            if not self._in_window(now):
                continue
            # Exponential backoff after failed recovery sends: 5m -> 10m -> 20m -> 40m -> 60m.
            fails = int(incident.get("recoveryFailCount") or 0)
            last_fail = incident.get("recoveryFailTs")
            if fails > 0 and last_fail is not None:
                backoff = min(3600.0, 300.0 * (2 ** min(fails - 1, 4)))
                if now - float(last_fail) < backoff:
                    continue
            agent = name.split(":", 1)[1] if ":" in name else name
            down = closed_ts - float(incident.get("lastSeenTs") or closed_ts)
            text = f"✅微信助理：{self._who(agent)}已恢复（{hhmm(incident['closedTs'])}），中断 {duration_text(down)}。"
            if self.alert(name, text, opened_ts=incident.get("openedTs"), suffix="ok"):
                self._save_incident(name, None)
            else:
                updated = dict(incident)
                updated["recoveryFailTs"] = now
                updated["recoveryFailCount"] = fails + 1
                self._save_incident(name, updated)

    def watchdog_tick(self, now: float | None = None) -> list:
        """One watchdog pass; returns the alert lines sent (for tests/logs)."""
        now = self.clock() if now is None else now
        sent = []
        if not self.settings["watchdogEnabled"]:
            return sent
        threshold = float(self.settings["watchdogThresholdMinutes"]) * 60
        repeat = float(self.settings["watchdogRepeatHours"]) * 3600
        armed_since = now - float(self.settings["watchdogArmedDays"]) * 86400
        with self.store.tx() as db:
            agents = [dict(row) for row in db.execute(
                "SELECT * FROM heartbeats WHERE retired=0 AND last_ts>=?", (armed_since,))]
            incidents = self.store.kv_get(db, "incidents", {}) or {}
        for row in agents:
            agent = row["agent"]
            name = f"heartbeat:{agent}"
            age = now - float(row["last_ts"])
            incident = incidents.get(name)
            if isinstance(incident, dict) and incident.get("closedTs"):
                incident = None if age > threshold else incident
            if age <= threshold:
                continue
            if row.get("quiet_until") and now < float(row["quiet_until"]):
                continue
            if not isinstance(incident, dict):
                incident = {"openedTs": float(row["last_ts"]) + threshold,
                            "lastSeenTs": float(row["last_ts"]), "alerts": 0,
                            "lastAlertTs": None, "lastFailTs": None}
                self.audit.append("heartbeat_missing", agent=agent, ageSeconds=round(age))
            if self._in_window(now):
                alerts = int(incident.get("alerts") or 0)
                due = alerts == 0 or (incident.get("lastAlertTs") is not None
                                      and now - float(incident["lastAlertTs"]) >= repeat
                                      and alerts < self.settings["watchdogMaxAlertsPerIncident"])
                # A failed send is retried at most every 5 minutes.
                retry_ok = incident.get("lastFailTs") is None or \
                    now - float(incident["lastFailTs"]) >= 300
                if due and retry_ok:
                    last = float(incident["lastSeenTs"])
                    if alerts == 0:
                        text = (f"⚠️微信助理：{self._who(agent)} {int(age // 60)} 分钟没有心跳"
                                f"（最后 {hhmm(last)}），提醒和命令通道暂停；网关正常。")
                    else:
                        text = (f"⚠️微信助理：{self._who(agent)}仍没有心跳"
                                f"（{hhmm(last)} 起，已 {duration_text(now - last)}）。")
                    if self.alert(name, text, opened_ts=incident["openedTs"], suffix=str(alerts + 1)):
                        incident["alerts"] = alerts + 1
                        incident["lastAlertTs"] = now
                        incident["lastFailTs"] = None
                        sent.append(text)
                    else:
                        incident["lastFailTs"] = now
            self._save_incident(name, incident)
        if self._in_window(now):
            self._flush_recoveries(now)
        self._last_watchdog_ts = now
        return sent

    def watchdog_state(self) -> dict:
        now = self.clock()
        with self.store.tx() as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM heartbeats ORDER BY agent")]
            incidents = self.store.kv_get(db, "incidents", {}) or {}
        agents = []
        for row in rows:
            incident = incidents.get(f"heartbeat:{row['agent']}")
            agents.append({
                "agent": row["agent"], "lastAt": iso(row["last_ts"]),
                "ageSeconds": round(now - float(row["last_ts"]), 1), "count": row["count"],
                "retired": bool(row["retired"]), "quietUntil": iso(row["quiet_until"]),
                "incidentOpen": bool(isinstance(incident, dict) and not incident.get("closedTs")),
                "alertsSent": int((incident or {}).get("alerts") or 0) if isinstance(incident, dict) else 0,
                "info": _loads(row["info_json"], {}),
            })
        return {"enabled": bool(self.settings["watchdogEnabled"]),
                "thresholdMinutes": self.settings["watchdogThresholdMinutes"],
                "window": f"{self.settings['watchdogWindowStartHour']:02d}:00-"
                          f"{self.settings['watchdogWindowEndHour']:02d}:00 Europe/London",
                "inWindow": self._in_window(now), "agents": agents}

    def _watch_loop(self):
        while not self._stop.wait(15.0):
            now = self.clock()
            try:
                if now - self._last_watchdog_ts >= float(self.settings["watchdogCheckSeconds"]):
                    self.watchdog_tick(now)
            except Exception:
                LOG.exception("agentx watchdog tick failed")
            try:
                if now - self._last_db_sample_ts >= float(self.settings["dbSampleSeconds"]):
                    self.sample_db()
            except Exception:
                LOG.exception("agentx db sample failed")

    # =========================================================================
    # GW1 health
    # =========================================================================
    def sample_db(self, *, force: bool = False, timeout: int = 45) -> dict | None:
        """Refresh the cached DB probe (bridge op ``agentx_admin_probe``)."""
        now = self.clock()
        self._last_db_sample_ts = now
        if self.worker is None:
            return self._db_sample
        app = self.app
        if not force and app is not None:
            if getattr(app, "phase", "connected") not in ("connected", "profile_cached"):
                return self._db_sample
            lock = getattr(app, "worker_lock", None)
            busy = getattr(app, "send_in_progress", None)
            previous = (self._db_sample or {}).get("sampledTs")
            overdue = (previous is None
                       or now - float(previous) > 2 * float(self.settings["dbSampleSeconds"]))
            # Fix 2026-10-28 (GW1): skipping while busy starved the sample for 15+
            # minutes under load.  Skip only while it is fresh; once overdue the
            # worker call waits for the lock (gateway gives it probe priority).
            if not overdue and ((lock is not None and lock.locked())
                                or (busy is not None and busy.is_set())):
                return self._db_sample
        try:
            data = self.worker("agentx_admin_probe", {"ownerWxid": self.settings["ownerWxid"]},
                               timeout)
            sample = dict(data) if isinstance(data, dict) else {"result": data}
        except Exception as exc:
            sample = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
        sample["sampledTs"] = now
        self._db_sample = sample
        return sample

    def quota_state(self) -> dict:
        now = self.clock()
        day = london_day(now)
        with self.store.tx() as db:
            counts = {row["class"]: row["n"] for row in db.execute(
                "SELECT class, COUNT(*) AS n FROM reservations WHERE day=? AND "
                "status IN ('reserved','consumed') GROUP BY class", (day,))}
            last = db.execute("SELECT MAX(COALESCE(completed_ts, created_ts)) FROM reservations "
                              "WHERE class='contact' AND status IN ('reserved','consumed')").fetchone()[0]
            last_pin = db.execute("SELECT MAX(COALESCE(completed_ts, created_ts)) FROM reservations "
                                  "WHERE class='pin' AND status IN ('reserved','consumed')").fetchone()[0]
        interval = self.settings["contactMinIntervalSeconds"]
        next_in = 0.0 if last is None else max(0.0, interval - (now - float(last)))
        pin_interval = self.settings["pinMinIntervalSeconds"]
        pin_next = 0.0 if last_pin is None or pin_interval <= 0 else max(
            0.0, pin_interval - (now - float(last_pin)))
        send_used, contact_used = counts.get("send", 0), counts.get("contact", 0)
        pin_used = counts.get("pin", 0)
        return {
            "day": day, "resetsInSeconds": round(seconds_until_london_midnight(now)),
            "send": {"used": send_used, "limit": self.settings["sendDailyLimit"],
                     "remaining": max(0, self.settings["sendDailyLimit"] - send_used),
                     "excludes": [FILEHELPER]},
            "contact": {"used": contact_used, "limit": self.settings["contactDailyLimit"],
                        "remaining": max(0, self.settings["contactDailyLimit"] - contact_used),
                        "minIntervalSeconds": interval, "nextAllowedInSeconds": round(next_in, 1),
                        "kinds": list(self.settings["contactWriteKinds"])},
            "pin": {"used": pin_used, "limit": self.settings["pinDailyLimit"],
                    "remaining": max(0, self.settings["pinDailyLimit"] - pin_used),
                    "minIntervalSeconds": pin_interval, "nextAllowedInSeconds": round(pin_next, 1),
                    "kinds": list(PIN_CLASS_KINDS)},
        }

    def health(self, *, fresh: bool = False) -> dict:
        if fresh:
            self.sample_db(force=True)
        app = self.app
        now = self.clock()
        phase = getattr(app, "phase", None) if app is not None else None
        keepalive = getattr(app, "_keepalive_state", {}) if app is not None else {}
        process_count = (keepalive or {}).get("processCount")
        logged_in = phase == "connected" and process_count != 0
        own = self.own_account_match()
        writes = read_pause_flag(self.home)
        queue = self.queue_state()
        allow_ui = bool(getattr(app, "allow_legacy_ui_writes", False)) if app is not None else False
        blocked = []
        if not logged_in:
            blocked.append("notLoggedIn")
        if own is not True:
            blocked.append("ownAccountMismatch" if own is False else "ownAccountUnknown")
        if not allow_ui:
            blocked.append("uiWriterDisabled")
        if writes.get("paused"):
            blocked.append("writesPaused")
        sample = self._db_sample or {}
        lag = sample.get("dbLagSeconds")
        db_errors = list(sample.get("errors") or [])
        if sample.get("error"):
            db_errors.append(sample["error"])
        with self.store.tx() as db:
            last_write = self.store.kv_get(db, "last_write", None)
        busy = {}
        if app is not None:
            for name, attr in (("bridgeBusy", "worker_lock"), ("sendInProgress", "send_in_progress"),
                               ("agentxUiInProgress", "agentx_in_progress")):
                obj = getattr(app, attr, None)
                if obj is not None:
                    busy[name] = bool(obj.locked() if hasattr(obj, "locked") else obj.is_set())
        sample_ts = sample.get("sampledTs")
        probe = self.probe_state()
        sample_age = None if not sample_ts else now - float(sample_ts)
        sample_stale = sample_age is not None and sample_age > max(
            300.0, 3 * float(self.settings["dbSampleSeconds"]))
        reasons = []
        if not logged_in:
            reasons.append("notLoggedIn")
        if own is False:
            reasons.append("ownAccountMismatch")
        if probe is not None and probe["stale"]:
            reasons.append("probeStale")
            if "probeStale" not in blocked:
                blocked.append("probeStale")
        if db_errors:
            reasons.append("dbErrors")
        if lag is not None and float(lag) >= float(self.settings["dbLagWarnSeconds"]):
            reasons.append("dbLag")
        if sample_stale:
            reasons.append("dbSampleStale")
        ok = not reasons
        return {
            "ok": ok,
            "stale": bool(probe is not None and probe["stale"]),
            "notOkReasons": reasons,
            "probe": probe,
            "lastProbeAt": (probe or {}).get("lastProbeAt"),
            "checkedAt": iso(now),
            "connection": phase,
            "loggedIn": logged_in,
            "wxid": getattr(app, "account", None) if app is not None else sample.get("wxid"),
            "ownerWxid": self.settings["ownerWxid"],
            "ownAccountMatch": own,
            "writerReady": not blocked,
            "writerBlockedBy": blocked,
            "writesPaused": bool(writes.get("paused")),
            "writes": writes,
            "lanes": self.lane_lengths(),
            "queue": queue,
            "lastWrite": last_write,
            "dbLagSeconds": lag,
            "db": {
                "sampledAt": iso(sample_ts) if sample_ts else None,
                "sampleAgeSeconds": round(now - float(sample_ts), 1) if sample_ts else None,
                "sampleStale": sample_stale,
                "wxid": sample.get("wxid"),
                "newestMessageAgeSeconds": sample.get("newestMessageAgeSeconds"),
                "writeShard": sample.get("writeShard"),
                "unkeyed": sample.get("unkeyed"),
                "errors": db_errors,
            },
            "quota": self.quota_state(),
            "heartbeat": self.watchdog_state(),
            "busy": busy,
            "module": MODULE_VERSION,
        }

    def capabilities(self) -> dict:
        return {"admin": {
            "module": MODULE_VERSION, "health": True, "writeKillSwitch": True,
            "sendQuotaPerDay": self.settings["sendDailyLimit"],
            "groupSendNeedsConfirmation": True,
            "contactWrites": {"minIntervalSeconds": self.settings["contactMinIntervalSeconds"],
                              "perDay": self.settings["contactDailyLimit"],
                              "kinds": list(self.settings["contactWriteKinds"])},
            "pinWrites": {"perDay": self.settings["pinDailyLimit"],
                          "minIntervalSeconds": self.settings["pinMinIntervalSeconds"],
                          "kinds": list(PIN_CLASS_KINDS)},
            "auditLog": "state/agentx-audit.jsonl", "opsLedger": True,
            "jobs": {"lanes": list(LANES), "kinds": [k for k in QUEUEABLE_KINDS if k in self.executors]},
            "heartbeatWatchdog": bool(self.settings["watchdogEnabled"]),
            "sendReadback": self.worker is not None,
        }}

    # =========================================================================
    # HTTP route dispatcher
    # =========================================================================
    def handle(self, method: str, path: str, query=None, body=None, role=None, headers=None):
        """Answer one of this module's routes; None when the path is not ours.

        ``role`` is the gateway's auth role ("full" / "read" / None);
        ``headers`` the request headers (only ``Idempotency-Key`` is read).
        Returns ``(status, payload, headers)``.
        """
        route = ROUTES.get((str(method).upper(), path))
        if route is None:
            return None
        auth, function = route
        if role not in ("full", "read"):
            return 401, {"error": "Local API key required"}, {}
        if auth == "full" and role != "full":
            return 403, {"error": "Read-only API key cannot perform writes"}, {}
        try:
            return function(self, query or {}, body if isinstance(body, dict) else {}, role, headers)
        except KeyError as exc:
            return 404, {"error": str(exc).strip("'\"")}, {}
        except ValueError as exc:
            return 400, {"error": str(exc)}, {}
        except Exception as exc:
            LOG.exception("agentx admin route %s %s failed", method, path)
            return 503, {"error": f"{type(exc).__name__}: {exc}"}, {}

    def readback(self, query: dict) -> dict:
        if self.worker is None:
            raise RuntimeError("bridge worker is not available")
        chat = exact_id(query.get("chatId"), "chatId")
        digest = str(query.get("textSha256") or "").strip().casefold()
        if not SHA256_RE.fullmatch(digest):
            raise ValueError("textSha256 must be 64 hex characters")
        payload = {
            "chatId": chat, "textSha256": digest,
            "afterSeq": _bounded_int(query.get("afterSeq"), 0, 0, 2 ** 62, "afterSeq"),
            "sinceTime": _bounded_int(query.get("sinceTime"), 0, 0, 2 ** 40, "sinceTime"),
            "timeoutSec": _bounded_int(query.get("timeoutSec"), 0, 0, 15, "timeoutSec"),
        }
        return self.worker("agentx_send_readback", payload, 60)


def _r_health(svc, query, body, role, headers):
    return 200, svc.health(fresh=_flag(query.get("fresh"))), {}


def _r_writes_get(svc, query, body, role, headers):
    return 200, svc.writes_state(), {}


def _r_writes_post(svc, query, body, role, headers):
    return 200, svc.set_writes_paused(body.get("paused"), body.get("reason"), by="api"), {}


def _r_ops(svc, query, body, role, headers):
    return 200, svc.ops(key=query.get("key"), batch=query.get("batch"), since=query.get("since"),
                        after_id=query.get("afterId"),
                        limit=_bounded_int(query.get("limit"), 100, 1, 500, "limit")), {}


def _r_jobs_get(svc, query, body, role, headers):
    return 200, svc.jobs(job_id=query.get("id"), batch=query.get("batch"),
                         status=query.get("status"), lane=query.get("lane"),
                         after_id=query.get("afterId"),
                         limit=_bounded_int(query.get("limit"), 100, 1, 500, "limit")), {}


def _r_jobs_post(svc, query, body, role, headers):
    header_key = headers.get("Idempotency-Key") if headers is not None else None
    status, payload = svc.submit_jobs(body, header_key or body.get("idempotencyKey"), role=role)
    return status, payload, {}


def _r_jobs_control(svc, query, body, role, headers):
    return 200, svc.control_jobs(body, role=role), {}


def _r_heartbeat_post(svc, query, body, role, headers):
    return 200, svc.heartbeat(body, role=role), {}


def _r_heartbeat_get(svc, query, body, role, headers):
    return 200, svc.watchdog_state(), {}


def _r_quota(svc, query, body, role, headers):
    return 200, svc.quota_state(), {}


def _r_readback(svc, query, body, role, headers):
    return 200, svc.readback(query), {}


ROUTES = {
    ("GET", "/v1/health"): ("read", _r_health),
    ("GET", "/v1/admin/writes"): ("read", _r_writes_get),
    ("POST", "/v1/admin/writes"): ("full", _r_writes_post),
    ("GET", "/v1/ops"): ("read", _r_ops),
    ("GET", "/v1/jobs"): ("read", _r_jobs_get),
    ("POST", "/v1/jobs"): ("full", _r_jobs_post),
    ("POST", "/v1/jobs/control"): ("full", _r_jobs_control),
    ("POST", "/v1/agent/heartbeat"): ("read", _r_heartbeat_post),
    ("GET", "/v1/agent/heartbeat"): ("read", _r_heartbeat_get),
    ("GET", "/v1/quota"): ("read", _r_quota),
    ("GET", "/v1/messages/readback"): ("read", _r_readback),
}


# ===========================================================================
# per-call bridge operations (run inside bridge_worker with an opened WeChatDB)
# ===========================================================================

BRIDGE_OPERATIONS = {"agentx_admin_probe": "db_probe", "agentx_send_readback": "send_readback"}
# Message.status of the owner's rows in the live profile (2026-10-27, counted
# over message_0/1): 2 = sent from this PC (origin_source 1, what gateway sends
# verify with) or older devices, 3 = synced from the phone (origin_source 2);
# both always carry a server_id.  1 (sending) and 5 (failed) are not confirmed.
CONFIRMED_MESSAGE_STATUSES = (2, 3, 4)
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def _decode_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raw = bytes(value) if isinstance(value, (bytes, bytearray, memoryview)) else str(value).encode()
    if raw.startswith(ZSTD_MAGIC):
        try:
            import zstandard

            with zstandard.ZstdDecompressor().stream_reader(raw) as reader:
                raw = reader.read(256 * 1024)
        except Exception:
            return ""
    try:
        return raw.decode("utf-8").rstrip("\x00")
    except UnicodeDecodeError:
        return ""


def _bridge_self(db) -> str:
    try:
        value = str(getattr(db, "wxid", "") or "")
    except Exception:
        value = ""
    return value if ID_RE.fullmatch(value) else OWNER_WXID


def _source_last_modified(db, rel: str):
    try:
        src = db._db_path(rel)
        latest = os.path.getmtime(src)
    except OSError:
        return None
    try:
        wal = db._wal_path(rel)
    except Exception:
        wal = None
    if wal:
        try:
            latest = max(latest, os.path.getmtime(wal))
        except OSError:
            pass
    return latest


def _stamp_last_modified(db, rel: str):
    stamp = os.path.join(db.workdir, rel.replace(os.sep, "__")) + ".stamp"
    try:
        with open(stamp, "r", encoding="ascii") as handle:
            parts = handle.read().split(",")
        return max(float(parts[1]), float(parts[3]))
    except (OSError, ValueError, IndexError):
        return None


def db_probe(db, payload: dict) -> dict:
    """GW1 DB facts: profile wxid, decrypted-copy lag, newest message age.

    For contact.db, session.db and every message shard the decrypted copy is
    refreshed (``db._open``) and its stamp compared with the live source
    (db + WAL mtime).  ``lagSeconds`` is 0 when the copy reflects the latest
    source write, otherwise how long the copy has been behind (now minus the
    source time the copy reflects).  Read-only.
    """
    started = time.perf_counter()
    now = time.time()
    payload = payload if isinstance(payload, dict) else {}
    owner = str(payload.get("ownerWxid") or OWNER_WXID)
    wxid = _bridge_self(db)
    unkeyed = set(getattr(db, "unkeyed", []) or [])
    rels = []
    for rel, path, _ in getattr(db, "_db_files", []):
        if os.path.basename(path) in ("contact.db", "session.db"):
            rels.append(rel)
    try:
        message_rels = list(db._message_dbs())
    except Exception:
        message_rels = []
    rels.extend(rel for rel in message_rels if rel not in rels)
    files, errors, lags = [], [], []
    write_shard, write_start = None, None
    newest = None
    for rel in rels:
        entry = {"rel": rel.replace("\\", "/")}
        if rel in unkeyed:
            entry["error"] = "unkeyed"
        else:
            try:
                conn = db._open(rel)
                try:
                    base = os.path.basename(rel.replace("\\", "/"))
                    if base == "session.db":
                        row = conn.execute("SELECT MAX(last_timestamp) FROM SessionTable").fetchone()
                        if row and row[0]:
                            newest = int(row[0])
                    elif rel in message_rels:
                        try:
                            row = conn.execute("SELECT timestamp FROM TimeStamp LIMIT 1").fetchone()
                            if row and row[0] is not None and (write_start is None or int(row[0]) > write_start):
                                write_shard, write_start = entry["rel"], int(row[0])
                        except sqlite3.Error:
                            pass
                finally:
                    conn.close()
            except Exception as exc:
                entry["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        source = _source_last_modified(db, rel)
        copy = _stamp_last_modified(db, rel)
        if source is None or copy is None:
            lag = None
        elif source > copy + 0.001:
            lag = round(max(0.0, now - copy), 1)
        else:
            lag = 0.0
        entry["lagSeconds"] = lag
        entry["sourceModifiedAt"] = iso(source) if source else None
        entry["copyReflectsAt"] = iso(copy) if copy else None
        if "error" in entry:
            errors.append(f"{entry['rel']}: {entry['error']}")
        if lag is not None:
            lags.append(lag)
        files.append(entry)
    return {
        "wxid": wxid,
        "ownerWxid": owner,
        "ownAccountMatch": wxid == owner,
        "dbLagSeconds": max(lags) if lags else None,
        "files": files,
        "errors": errors,
        "unkeyed": sorted(rel.replace("\\", "/") for rel in unkeyed),
        "writeShard": write_shard,
        "newestMessageTime": newest,
        "newestMessageAgeSeconds": round(now - newest, 1) if newest else None,
        "checkedAt": iso(now),
        "timings": {"totalMs": round((time.perf_counter() - started) * 1000)},
    }


def _readback_scan(db, chat: str, me: str, digest: str, after_seq: int, since: int):
    table = "Msg_" + hashlib.md5(chat.encode("utf-8"), usedforsecurity=False).hexdigest()
    unkeyed = set(getattr(db, "unkeyed", []) or [])
    prefix = me + ":\n"
    scanned = 0
    for rel in db._message_dbs():
        if rel in unkeyed:
            continue
        conn = db._open(rel)
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                (table,)).fetchone():
                continue
            row = conn.execute("SELECT rowid FROM Name2Id WHERE user_name=?", (me,)).fetchone()
            if not row:
                continue
            self_id = int(row[0])
            clauses, params = ["sort_seq > ?"], [int(after_seq)]
            if since:
                clauses.append("create_time >= ?")
                params.append(int(since))
            rows = conn.execute(
                "SELECT local_id, server_id, local_type, real_sender_id, create_time, "
                "message_content, sort_seq, status, origin_source "
                f'FROM "{table}" WHERE {" AND ".join(clauses)} '
                "AND (local_type & 4294967295) = 1 AND real_sender_id = ? "
                "ORDER BY sort_seq ASC LIMIT 500", [*params, self_id]).fetchall()
            for item in rows:
                scanned += 1
                content = _decode_text(item[5])
                if content.startswith(prefix):
                    content = content[len(prefix):]
                if hashlib.sha256(canonical_text(content).encode("utf-8")).hexdigest() != digest:
                    continue
                server_id = int(item[1] or 0)
                status = int(item[7] or 0)
                origin = int(item[8] or 0)
                return {
                    "localId": int(item[0] or 0), "serverId": server_id,
                    "seq": int(item[6] or 0), "messageTime": int(item[4] or 0),
                    "fromSelf": True, "status": status, "originSource": origin,
                    "sentFromThisPc": origin == 1,
                    "serverConfirmed": status in CONFIRMED_MESSAGE_STATUSES and server_id != 0,
                    "messageShard": rel.replace("\\", "/"),
                }, scanned
        finally:
            conn.close()
    return None, scanned


def send_readback(db, payload: dict) -> dict:
    """GW9 strict readback: the owner's own text message with this sha256.

    Payload: ``chatId``, ``textSha256`` (canonical UTF-8 text), optional
    ``afterSeq`` and/or ``sinceTime`` (default: last 15 minutes) and
    ``timeoutSec`` (0-15, polls every 0.5 s).  ``verified`` requires
    fromSelf + same hash + server confirmation (status 2/3/4 and a server_id);
    ``sentFromThisPc`` tells a gateway send (origin_source 1) from a phone one.
    Read-only.
    """
    started = time.perf_counter()
    payload = payload if isinstance(payload, dict) else {}
    chat = exact_id(payload.get("chatId"), "chatId")
    digest = str(payload.get("textSha256") or "").strip().casefold()
    if not SHA256_RE.fullmatch(digest):
        raise ValueError("textSha256 must be 64 hex characters")
    after_seq = max(0, int(payload.get("afterSeq") or 0))
    since = max(0, int(payload.get("sinceTime") or 0))
    if not after_seq and not since:
        since = int(time.time()) - 900
    timeout = max(0.0, min(float(payload.get("timeoutSec") or 0), 15.0))
    me = _bridge_self(db)
    deadline = time.monotonic() + timeout
    polls = scanned_total = 0
    while True:
        polls += 1
        found, scanned = _readback_scan(db, chat, me, digest, after_seq, since)
        scanned_total += scanned
        if found:
            return {"chatId": chat, "textSha256": digest, "found": True,
                    "verified": bool(found["serverConfirmed"]), **found,
                    "polls": polls, "scanned": scanned_total,
                    "timings": {"totalMs": round((time.perf_counter() - started) * 1000)}}
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    return {"chatId": chat, "textSha256": digest, "found": False, "verified": False, "seq": None,
            "afterSeq": after_seq, "sinceTime": since, "polls": polls, "scanned": scanned_total,
            "timings": {"totalMs": round((time.perf_counter() - started) * 1000)}}
