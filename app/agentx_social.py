"""Friend requests from a chat card and group invites (2026-12-03).

Resident half (loaded by gateway.py; a change needs a gateway restart).  The UI
and database half is ``agentx_social_ui.py`` (loaded by bridge_worker
subprocesses only).

    POST /v1/contacts/friend-requests   kind friendAdd
    POST /v1/groups/invite              kind groupInvite
    GET  same paths ?key=K              ledger + read-only readback

Every request names ``mode``:

* ``plan``      read-only database plan; never touches the UI, no ledger.
* ``preflight`` walks the UI up to the last screen and cancels; no ledger,
                no submit button is ever pressed.
* ``execute``   needs ``confirmation="USER_COMMAND"`` and the seq of a
                command the owner typed by hand into 文件传输助手
                (``/加好友 <昵称>`` / ``/拉群 <群名> <成员…>``) at most 600 s old.

Safety rails (all hot-reloaded, all fail closed):

* ``state/social-limits.json``: switches (default off), allow-lists (default
  empty), rate limits, optional ``expiresAt`` after which everything reads as
  off.
* ``state/social-watched-groups.json``: groups watched by an auto-reply duty;
  inviting into one needs ``watchAck.ignoresMembers`` naming exactly the
  invited members.  Unreadable file = every group counts as watched.
* ``state/SOCIAL_UNSAFE``: written when the UI could not be proven restored
  (or a worker was killed); every preflight/execute answers 423 until a
  person removes it (``python agentx_social.py --clear-unsafe --reason …``).
* ``state/social-freeze.json``: a 「操作频繁」 hint freezes friend requests 24 h.
* ``state/social-ops.sqlite3``: idempotency ledger (execute only), object
  claims (one key per card / group member) and rate-limit slots.
* ``state/social-actions.jsonl``: one line per request (plan and preflight
  too); never message text, tickets or keys.

Time budget: one POST never exceeds ``request_budget_seconds(mode)`` which a
unit test keeps below the Mac write proxy's 200 s and below the 300 s after
which an unfinished claim is treated as indeterminate.
"""
from __future__ import annotations

import argparse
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
from pathlib import Path

LOG = logging.getLogger("wechat-gateway.agentx-social")

MODULE_VERSION = "agentx-social/1.2.0"
FRIEND_PATH = "/v1/contacts/friend-requests"
INVITE_PATH = "/v1/groups/invite"
SOCIAL_PATHS = {FRIEND_PATH: "friendAdd", INVITE_PATH: "groupInvite"}
MODES = ("plan", "preflight", "execute")
USER_COMMAND = "USER_COMMAND"
FRIEND_VERB = "/加好友"
INVITE_VERB = "/拉群"

ID_RE = re.compile(r"[A-Za-z0-9_@.\-]{1,160}")
KEY_RE = re.compile(r"[A-Za-z0-9._:-]{16,200}")
SEQ_RE = re.compile(r"s:\d{1,20}:\d{1,4}:\d{1,20}")
NAME_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")

# ---------------------------------------------------------------- time budget
# Mac write proxy SLOW_PATHS timeout (work/mac_write_proxy.py).
PROXY_TIMEOUT_S = 200
# A claim still in_progress after this long counts as indeterminate.
IN_PROGRESS_STALE_S = 300
# Bridge lock wait for the UI worker (gateway WORKER_LOCK_WAIT["ui"] is 45 s;
# social requests use a shorter wait so the whole request fits the proxy).
UI_LOCK_WAIT_S = 15.0
READ_LOCK_WAIT_S = 15.0
# execute: 135 s so that a submit (which needs agentx_social_ui.post_submit_worst_s
# + 20 s left before the kill) can still start after a slow navigation.
WORKER_TIMEOUT_S = {"plan": 45, "preflight": 110, "execute": 135, "readback": 45}
# Inside the worker no new UI step starts later than this many seconds before
# the outer timeout, so the finally-cleanup (cancel/close only) always fits.
WORKER_CLEANUP_RESERVE_S = 25
# After a worker was killed by the outer timeout: one cleanup worker that only
# presses 取消/关闭 or posts WM_CLOSE to leftover popups.
CLEANUP_LOCK_WAIT_S = 10.0
CLEANUP_TIMEOUT_S = 25
REQUEST_OVERHEAD_S = 10


def request_budget_seconds(mode: str) -> float:
    """Worst case wall time of one POST in ``mode`` (lock waits + workers + cleanup)."""
    if mode == "plan":
        return READ_LOCK_WAIT_S + WORKER_TIMEOUT_S["plan"] + REQUEST_OVERHEAD_S
    return (UI_LOCK_WAIT_S + WORKER_TIMEOUT_S[mode] + CLEANUP_LOCK_WAIT_S + CLEANUP_TIMEOUT_S
            + REQUEST_OVERHEAD_S)


def worker_step_budget_seconds(mode: str) -> float:
    """Seconds the worker may spend starting UI steps (the rest is cleanup reserve)."""
    return float(WORKER_TIMEOUT_S[mode] - WORKER_CLEANUP_RESERVE_S)


# ---------------------------------------------------------------- limits file
DEFAULT_LIMITS = {
    "friendAddEnabled": False,
    "groupInviteEnabled": False,
    "friendAddAllowedNicknames": [],
    "friendAddAllowedSources": [],          # "chatId:localId", e.g. "merrycat:8"
    "groupInviteAllowedGroups": [],
    "groupInviteAllowedMembers": [],
    "friendVerifyTexts": ["我是示例用户"],
    "friendPermissionDefault": "chatOnly",
    "friendAddDailyLimit": 3,
    "friendAddMinIntervalSeconds": 600,
    "friendAddSameTargetCooldownHours": 24,
    "groupInviteDailyLimit": 6,
    "groupInviteMinIntervalSeconds": 120,
    "groupInviteMaxMembersPerOp": 3,
    "groupInviteMaxGroupSize": 35,
    "preflightDailyLimit": 6,
    "preflightMinIntervalSeconds": 60,
    "maxAttemptsPerKey": 2,
    "ownerIdleSeconds": 300,
    "commandMaxAgeSeconds": 600,
    "expiresAt": None,
}
LIST_KEYS = ("friendAddAllowedNicknames", "friendAddAllowedSources", "groupInviteAllowedGroups",
             "groupInviteAllowedMembers", "friendVerifyTexts")
BOOL_KEYS = ("friendAddEnabled", "groupInviteEnabled")
INT_LIMITS = {
    "friendAddDailyLimit": (0, 20), "friendAddMinIntervalSeconds": (0, 86400),
    "friendAddSameTargetCooldownHours": (0, 24 * 30), "groupInviteDailyLimit": (0, 50),
    "groupInviteMinIntervalSeconds": (0, 86400), "groupInviteMaxMembersPerOp": (1, 10),
    "groupInviteMaxGroupSize": (3, 200), "preflightDailyLimit": (0, 50),
    "preflightMinIntervalSeconds": (0, 86400), "maxAttemptsPerKey": (1, 3),
    "ownerIdleSeconds": (0, 3600), "commandMaxAgeSeconds": (60, 600),
}
PERMISSIONS = ("chatOnly", "asIs")

# Groups whose chats are answered by an auto-reply duty (登记名单): inviting
# into them needs an explicit watchAck.  Written to state on first start when
# the file is missing; unreadable/corrupt file = every group is "watched".
DEFAULT_WATCHED_GROUPS = {
    "groups": {
        "90000000001@chatroom": {"name": "示例学习群", "watchers": ["com.example.wechat-watch"]},
        "90000000002@chatroom": {"name": "客户沟通群A",
                                 "watchers": ["com.example.wechat-watch-a"]},
        "90000000003@chatroom": {"name": "客户沟通群B",
                                 "watchers": ["com.example.wechat-watch-b"]},
    }
}

# Picker baseline (round 3): written by the read-only invite_picker probe when it
# reached the real picker (agentx_social_ui.write_picker_baseline).  Group-invite
# preflight/execute answer 423 blockedBy=pickerBaseline when it is missing, was
# taken on another Weixin build, did not read every option unticked, or saw no
# toggle at all and the owner has not confirmed by eye that none is hidden.
# Both files are read on every request (hot).
PICKER_BASELINE_FILE = "social-picker-baseline.json"
WEIXIN_BUILD_FILE = "weixin-build.json"


def _toggle_sig(item) -> list:
    return [str(item.get("type") or ""), str(item.get("class") or "")[:40], str(item.get("aid") or "")[:40],
            str(item.get("name") or "")[:30]]


def read_picker_baseline(state_dir: Path) -> dict:
    """Gate view of the picker baseline against the running Weixin build (never raises)."""
    view = {"ok": False, "reason": None, "file": "missing", "baselineBuild": None, "runningBuild": None,
            "toggleCount": None}
    try:
        build_data = json.loads((state_dir / WEIXIN_BUILD_FILE).read_text(encoding="utf-8"))
        if isinstance(build_data, dict) and build_data.get("live") is True \
                and isinstance(build_data.get("build"), str) and build_data["build"]:
            view["runningBuild"] = build_data["build"]
    except Exception:
        pass
    try:
        raw = (state_dir / PICKER_BASELINE_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        view["reason"] = ("no picker baseline: run the read-only invite_picker probe until it reaches the "
                          "picker (state/social-picker-baseline.json)")
        return view
    except Exception as exc:
        view.update(file="unreadable", reason=f"picker baseline unreadable: {type(exc).__name__}")
        return view
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not an object")
        toggles = data.get("toggles")
        if not isinstance(toggles, list) or not all(isinstance(t, dict) for t in toggles):
            raise ValueError("toggles is not a list of objects")
    except Exception as exc:
        view.update(file="corrupt", reason=f"picker baseline corrupt: {exc}"[:200])
        return view
    view.update(file="ok", baselineBuild=data.get("weixinBuild"), toggleCount=len(toggles),
                writtenAt=data.get("writtenAt"))
    if data.get("reachedPicker") is not True:
        view["reason"] = "the picker baseline was not taken in the picker (reachedPicker is not true)"
    elif not isinstance(data.get("weixinBuild"), str) or not data["weixinBuild"]:
        view["reason"] = "the picker baseline has no Weixin build"
    elif view["runningBuild"] is None:
        view["reason"] = "the running Weixin build is unknown (state/weixin-build.json missing or not live)"
    elif data["weixinBuild"] != view["runningBuild"]:
        view["reason"] = (f"the picker baseline was taken on Weixin {data['weixinBuild']}, the running build is "
                          f"{view['runningBuild']}: run the invite_picker probe again")
    elif data.get("shareHistoryOk") is not True:
        view["reason"] = "the picker baseline did not read every option of the picker as unticked"
    elif any(t.get("checked") is not False for t in toggles):
        view["reason"] = "a toggle in the picker baseline is not recorded as unticked"
    elif not toggles and data.get("ownerConfirmedNoHiddenOption") is not True:
        view["reason"] = ("the picker exposed no toggle at all; this cannot prove there is no hidden "
                          "share-history option: the owner must look at the picker and set "
                          "ownerConfirmedNoHiddenOption to true in the baseline file")
    else:
        view["ok"] = True
        view["toggles"] = [dict(zip(("type", "class", "aid", "name"), _toggle_sig(t))) for t in toggles]
    return view


# Final / blocking states of an object claim (one card source / nickname,
# one group member).  Claims in any of these block every *other* key.
BLOCKING_TARGET_STATES = ("in_progress", "requested", "indeterminate", "verified", "unsafe")
# Outcomes after which nothing was sent: the claim is released and the slot refunded.
NOTHING_SENT = ("failed_retryable", "aborted_unsent", "needsOwnerApproval", "inviteRequiresConsent",
                "rejected", "blocked", "limited")
# Outcomes the gateway may answer for a POST and their HTTP status.
STATUS_HTTP = {
    "planned": 200, "preflight_ok": 200, "verified": 200, "requested": 202,
    "needsOwnerApproval": 200, "inviteRequiresConsent": 200, "aborted_unsent": 200,
    "indeterminate": 200, "unsafe_state": 200, "failed_retryable": 503,
}
# Retry of the same key is only allowed after these (nothing reached Weixin).
RETRYABLE = ("failed_retryable", "aborted_unsent")


class SocialError(Exception):
    """A refusal before any UI action: (http status, status, message, extra)."""

    def __init__(self, http: int, status: str, message: str, **extra):
        super().__init__(message)
        self.http, self.status, self.extra = http, status, extra


# ---------------------------------------------------------------- helpers
def utc_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc).isoformat()


def london_day(ts: float) -> str:
    try:
        from agentx_admin import london_day as admin_day  # same rule as the admin budgets
        return admin_day(ts)
    except Exception:  # pragma: no cover - fallback (UTC day)
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def seconds_until_london_midnight(ts: float) -> float:
    try:
        from agentx_admin import seconds_until_london_midnight as admin_left
        return admin_left(ts)
    except Exception:  # pragma: no cover
        return 3600.0


def sha(value) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _clean_name(value, field: str, max_chars: int = 64) -> str:
    if not isinstance(value, str):
        raise SocialError(400, "rejected", f"{field} must be a string")
    if value != value.strip() or not value or len(value) > max_chars or NAME_FORBIDDEN.search(value):
        raise SocialError(400, "rejected",
                          f"{field} must be 1-{max_chars} characters without outer spaces or control characters")
    return value


def _exact_id(value, field: str) -> str:
    text = value if isinstance(value, str) else ""
    if not ID_RE.fullmatch(text) or ".." in text:
        raise SocialError(400, "rejected", f"{field} must be one exact wxid or chatroom id")
    return text


def _parse_expiry(value):
    if value in (None, ""):
        return None
    try:
        text = str(value).strip().replace("Z", "+00:00")
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    except Exception:
        return "invalid"


# ---------------------------------------------------------------- hot config
class JsonFile:
    """A JSON file re-read whenever its mtime/size changes."""

    def __init__(self, path: Path, parse):
        self.path = Path(path)
        self.parse = parse
        self._lock = threading.Lock()
        self._stamp = object()
        self._value = None

    def get(self):
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            stamp = None
        except OSError as exc:
            stamp = ("error", type(exc).__name__)
        with self._lock:
            if stamp != self._stamp:
                self._stamp = stamp
                self._value = self.parse(self.path, stamp)
            return self._value


def parse_limits(path: Path, stamp) -> dict:
    """Merged limits; any problem reads as all switches off and empty lists."""
    limits = json.loads(json.dumps(DEFAULT_LIMITS))
    limits["source"] = str(path)
    if stamp is None:
        limits["fileState"] = "missing"
        return limits
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("not a JSON object")
        for key, value in raw.items():
            if key not in DEFAULT_LIMITS:
                continue
            if key in BOOL_KEYS:
                if not isinstance(value, bool):
                    raise ValueError(f"{key} must be true or false")
            elif key in LIST_KEYS:
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    raise ValueError(f"{key} must be a list of strings")
            elif key in INT_LIMITS:
                low, high = INT_LIMITS[key]
                if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                    raise ValueError(f"{key} must be an integer {low}..{high}")
            elif key == "friendPermissionDefault":
                if value not in PERMISSIONS:
                    raise ValueError("friendPermissionDefault must be chatOnly or asIs")
            limits[key] = value
        limits["fileState"] = "ok"
    except Exception as exc:
        limits = json.loads(json.dumps(DEFAULT_LIMITS))
        limits["source"] = str(path)
        limits["fileState"] = f"invalid ({type(exc).__name__}: {str(exc)[:80]}); all switches off"
    return limits


def effective_limits(limits: dict, now: float) -> dict:
    """``limits`` with switches forced off once ``expiresAt`` has passed (or is invalid)."""
    out = dict(limits)
    expiry = _parse_expiry(limits.get("expiresAt"))
    expired = expiry == "invalid" or (expiry is not None and now >= expiry)
    out["expired"] = bool(expired)
    if expired:
        out["friendAddEnabled"] = out["groupInviteEnabled"] = False
        for key in ("friendAddAllowedNicknames", "friendAddAllowedSources", "groupInviteAllowedGroups",
                    "groupInviteAllowedMembers"):
            out[key] = []
    return out


def parse_watched(path: Path, stamp) -> dict:
    if stamp is None:
        return {"failClosed": True, "groups": {}, "fileState": "missing; every group counts as watched"}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        groups = raw.get("groups") if isinstance(raw, dict) else None
        if not isinstance(groups, dict):
            raise ValueError("groups must be an object")
        clean = {}
        for gid, info in groups.items():
            if not isinstance(gid, str) or not gid.endswith("@chatroom") or not ID_RE.fullmatch(gid):
                raise ValueError("group ids must be exact chatroom ids")
            info = info if isinstance(info, dict) else {}
            clean[gid] = {"name": str(info.get("name") or "")[:64],
                          "watchers": [str(w)[:80] for w in (info.get("watchers") or []) if isinstance(w, str)]}
        return {"failClosed": False, "groups": clean, "fileState": "ok"}
    except Exception as exc:
        return {"failClosed": True, "groups": {},
                "fileState": f"invalid ({type(exc).__name__}); every group counts as watched"}


# ---------------------------------------------------------------- validation
def validate(kind: str, body) -> dict:
    """Normalized request (raises SocialError 400)."""
    if not isinstance(body, dict):
        raise SocialError(400, "rejected", "body must be a JSON object")
    mode = body.get("mode")
    dry_run_only = None
    if mode is None:
        # no mode at all: never act, only say what would be done
        mode = "plan"
        dry_run_only = "no mode given; only a dry run (plan) was made, nothing was touched"
    if mode not in MODES:
        raise SocialError(400, "rejected", "mode must be plan, preflight or execute")
    out = {"mode": mode}
    if kind == "friendAdd":
        source = body.get("source")
        if not isinstance(source, dict) or source.get("kind") != "card":
            raise SocialError(400, "rejected", "source must be {kind:'card', chatId, localId}; only cards are supported")
        chat = _exact_id(source.get("chatId"), "source.chatId")
        if chat.endswith("@chatroom") or chat == "filehelper":
            raise SocialError(400, "rejected", "source.chatId must be a private chat")
        local_id = source.get("localId")
        if isinstance(local_id, bool) or not isinstance(local_id, int) or not 1 <= local_id <= 2 ** 62:
            raise SocialError(400, "rejected", "source.localId must be a positive integer")
        out["source"] = {"kind": "card", "chatId": chat, "localId": local_id}
        out["expectedNickname"] = _clean_name(body.get("expectedNickname"), "expectedNickname")
        verify = body.get("verifyText")
        if not isinstance(verify, str) or not verify or len(verify) > 50 or NAME_FORBIDDEN.search(verify):
            raise SocialError(400, "rejected", "verifyText must be 1-50 characters on one line")
        out["verifyText"] = verify
        permission = body.get("permission", None)
        if permission is not None and permission not in PERMISSIONS:
            raise SocialError(400, "rejected", "permission must be chatOnly or asIs")
        out["permission"] = permission
    elif kind == "groupInvite":
        group = _exact_id(body.get("groupId"), "groupId")
        if not group.endswith("@chatroom"):
            raise SocialError(400, "rejected", "groupId must be a chatroom id")
        out["groupId"] = group
        out["expectedGroupName"] = _clean_name(body.get("expectedGroupName"), "expectedGroupName")
        members = body.get("members")
        if not isinstance(members, list) or not members:
            raise SocialError(400, "rejected", "members must be a non-empty list")
        seen, clean = set(), []
        for item in members:
            if not isinstance(item, dict):
                raise SocialError(400, "rejected", "each member must be {username, expectedName}")
            user = _exact_id(item.get("username"), "members[].username")
            if user.endswith("@chatroom") or user.startswith("gh_") or user == "filehelper":
                raise SocialError(400, "rejected", "members must be personal contacts")
            name = _clean_name(item.get("expectedName"), "members[].expectedName")
            if re.search(r"\s", name):
                raise SocialError(400, "rejected",
                                  "members[].expectedName must not contain spaces (the /拉群 command splits on spaces)")
            if user in seen:
                raise SocialError(400, "rejected", "members must not repeat")
            seen.add(user)
            clean.append({"username": user, "expectedName": name})
        out["members"] = clean
        if re.search(r"\s", out["expectedGroupName"]):
            raise SocialError(400, "rejected", "expectedGroupName must not contain spaces")
        ack = body.get("watchAck")
        if ack is not None:
            ignores = ack.get("ignoresMembers") if isinstance(ack, dict) else None
            if not isinstance(ignores, list) or not all(isinstance(u, str) for u in ignores):
                raise SocialError(400, "rejected", "watchAck must be {ignoresMembers: [wxid, ...]}")
            out["watchAck"] = {"ignoresMembers": sorted(set(ignores))}
        else:
            out["watchAck"] = None
        if body.get("allowMarkRead") not in (None, True, False):
            raise SocialError(400, "rejected", "allowMarkRead must be true or false")
        out["allowMarkRead"] = body.get("allowMarkRead") is True
    else:
        raise SocialError(400, "rejected", f"unknown social kind {kind!r}")
    if mode == "execute":
        seq = body.get("userCommandSeq")
        if body.get("confirmation") != USER_COMMAND or not isinstance(seq, str) or not SEQ_RE.fullmatch(seq):
            # without the confirmation pair an execute request is only a dry run
            out["mode"] = "plan"
            dry_run_only = ("execute runs only on the owner's own hand-typed command: "
                            f"confirmation must be {USER_COMMAND!r} with userCommandSeq "
                            "s:<sort_seq>:<shard>:<local_id>; only a dry run (plan) was made, nothing was touched")
        else:
            out["userCommandSeq"] = seq
    if dry_run_only:
        out["dryRunOnly"] = dry_run_only
    return out


def request_hash(kind: str, req: dict) -> str:
    """Identity of a request for the idempotency ledger: mode counts, the command seq
    and the watch acknowledgement do not (a fresh command may retry the same key)."""
    core = {k: v for k, v in req.items() if k not in ("userCommandSeq", "watchAck", "allowMarkRead")}
    return sha({"kind": kind, **core})


def admin_target(kind: str, req: dict) -> str:
    """Target given to agentx_admin.gate (must match its ID_RE)."""
    return req["source"]["chatId"] if kind == "friendAdd" else req["groupId"]


def object_targets(kind: str, req: dict) -> list:
    if kind == "friendAdd":
        src = req["source"]
        return [f"card:{src['chatId']}:{src['localId']}", f"nick:{req['expectedNickname']}"]
    return [f"group:{req['groupId']}:{m['username']}" for m in req["members"]]


def command_text(kind: str, req: dict) -> str:
    if kind == "friendAdd":
        return f"{FRIEND_VERB} {req['expectedNickname']}"
    return " ".join([INVITE_VERB, req["expectedGroupName"]] + [m["expectedName"] for m in req["members"]])


def mask(value) -> str | None:
    if value in (None, ""):
        return None
    text = str(value)
    return text if len(text) <= 4 else "…" + text[-4:]


# ---------------------------------------------------------------- the ledger
SCHEMA = """
CREATE TABLE IF NOT EXISTS ops (
  key TEXT PRIMARY KEY, kind TEXT NOT NULL, mode TEXT NOT NULL, request_hash TEXT NOT NULL,
  status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 1, dispatch_attempted INTEGER,
  request_sent INTEGER, command_seq TEXT, targets_json TEXT, request_json TEXT,
  result_json TEXT, readback_json TEXT, created_ts REAL NOT NULL, updated_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS targets (
  target TEXT PRIMARY KEY, kind TEXT NOT NULL, key TEXT NOT NULL, status TEXT NOT NULL,
  request_sent INTEGER, updated_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS slots (
  key TEXT NOT NULL, klass TEXT NOT NULL, day TEXT NOT NULL, status TEXT NOT NULL,
  created_ts REAL NOT NULL, completed_ts REAL, PRIMARY KEY (key, klass, created_ts)
);
CREATE TABLE IF NOT EXISTS releases (
  ts REAL NOT NULL, key TEXT NOT NULL, reason TEXT NOT NULL
);
"""


class SocialStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=10)
        try:
            conn.executescript(SCHEMA)  # executescript commits on its own
        finally:
            conn.close()

    @contextmanager
    def tx(self, immediate: bool = False):
        conn = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def get(self, key: str):
        with self.tx() as db:
            row = db.execute("SELECT * FROM ops WHERE key=?", (key,)).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------- the service
class SocialService:
    """Plan / preflight / execute orchestration in the gateway process.

    ``run_worker(op, payload, *, timeout, priority, lock_wait)`` runs one
    bridge_worker op and returns its data or raises an exception carrying
    ``details`` (gateway.BridgeWorkerError).  ``admin`` is the gateway's
    agentx_admin.AdminService (own account, kill switch, ops ledger,
    command claims).  ``connected()`` is True when the native UI writer is up.
    """

    def __init__(self, home, run_worker, admin=None, *, connected=None, clock=None):
        self.home = Path(home)
        self.state = self.home / "state"
        self.state.mkdir(parents=True, exist_ok=True)
        self.run_worker = run_worker
        self.admin = admin
        self.connected = connected or (lambda: True)
        self.clock = clock or time.time
        self.limits_file = JsonFile(self.state / "social-limits.json", parse_limits)
        self.watched_path = self.state / "social-watched-groups.json"
        if not self.watched_path.exists():
            self._write_json(self.watched_path, DEFAULT_WATCHED_GROUPS)
        self.watched_file = JsonFile(self.watched_path, parse_watched)
        self.unsafe_path = self.state / "SOCIAL_UNSAFE"
        self.freeze_path = self.state / "social-freeze.json"
        self.log_path = self.state / "social-actions.jsonl"
        self.store = SocialStore(self.state / "social-ops.sqlite3")
        self._lock = threading.Lock()        # ledger transactions
        self._ui_lock = threading.Lock()     # one social UI request at a time
        self._log_lock = threading.Lock()

    # -- config views
    def limits(self) -> dict:
        return effective_limits(self.limits_file.get(), self.clock())

    def watched(self) -> dict:
        return self.watched_file.get()

    def capabilities(self) -> dict:
        lim = self.limits()
        numbers = {k: lim[k] for k in INT_LIMITS}
        return {
            "friendAdd": {"enabled": bool(lim["friendAddEnabled"]), "path": FRIEND_PATH,
                          "modes": list(MODES), "sources": ["card"], "confirmation": USER_COMMAND,
                          "commandVerb": FRIEND_VERB},
            "groupInvite": {"enabled": bool(lim["groupInviteEnabled"]), "path": INVITE_PATH,
                            "modes": list(MODES), "confirmation": USER_COMMAND, "commandVerb": INVITE_VERB,
                            "watchAckFor": sorted(self.watched()["groups"]),
                            "watchFailClosed": bool(self.watched()["failClosed"]),
                            "pickerBaseline": {k: v for k, v in self.picker_baseline().items()
                                               if k in ("ok", "reason", "baselineBuild", "runningBuild",
                                                        "toggleCount")}},
            "socialLimits": {**numbers, "expired": lim["expired"], "fileState": lim["fileState"],
                             "expiresAt": lim.get("expiresAt"),
                             "unsafe": self.unsafe_path.exists(), "frozenUntil": self.frozen_until(),
                             "module": MODULE_VERSION,
                             "requestBudgetSeconds": {m: request_budget_seconds(m) for m in MODES}},
        }

    # -- flag files
    @staticmethod
    def _write_json(path: Path, value) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)

    def mark_unsafe(self, key, stage, failed, detail="") -> None:
        record = {"at": utc_iso(self.clock()), "key": key, "stage": stage, "failed": list(failed or []),
                  "detail": str(detail)[:300],
                  "clear": "python agentx_social.py --clear-unsafe --reason <why> (after checking the Weixin UI)"}
        self._write_json(self.unsafe_path, record)
        self._audit("social_unsafe", key=key, stage=stage, failed=list(failed or []))

    def unsafe_state(self):
        try:
            return json.loads(self.unsafe_path.read_text(encoding="utf-8") or "{}") or {"present": True}
        except FileNotFoundError:
            return None
        except Exception:
            return {"present": True, "unreadable": True}

    def frozen_until(self):
        try:
            data = json.loads(self.freeze_path.read_text(encoding="utf-8"))
            until = float(data.get("untilTs") or 0)
        except FileNotFoundError:
            return None
        except Exception:
            return utc_iso(self.clock() + 86400)  # unreadable: treat as frozen
        return utc_iso(until) if until > self.clock() else None

    def freeze_friend_adds(self, reason: str) -> None:
        until = self.clock() + 86400
        self._write_json(self.freeze_path, {"untilTs": until, "until": utc_iso(until), "reason": reason[:120],
                                            "at": utc_iso(self.clock())})
        self._audit("social_frozen", reason=reason[:120])

    # -- logging
    def _audit(self, event: str, **fields) -> None:
        if self.admin is not None and getattr(self.admin, "audit", None) is not None:
            try:
                self.admin.audit.append(event, **{k: v for k, v in fields.items() if v is not None})
            except Exception:
                LOG.exception("social audit append failed")

    def log(self, **fields) -> None:
        line = {"ts": utc_iso(self.clock()), "module": MODULE_VERSION}
        for k, v in fields.items():
            if k in ("verifyText", "text", "content", "ticket", "antispamticket"):
                continue
            line[k] = v
        raw = json.dumps(line, ensure_ascii=False, default=str)
        with self._log_lock:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(raw + "\n")

    # ------------------------------------------------------------ entry points
    def handle_post(self, path: str, body, key: str, role=None) -> tuple:
        """(http status, payload, headers) for a POST to a social path."""
        kind = SOCIAL_PATHS[path]
        started = self.clock()
        req = None
        try:
            req = validate(kind, body)
            dry_run_only = req.pop("dryRunOnly", None)
            if req["mode"] == "plan":
                status, payload, headers = self._plan(kind, req, key)
                if dry_run_only:
                    payload["dryRunOnly"] = dry_run_only
                    payload["requestedMode"] = body.get("mode")
            elif req["mode"] == "preflight":
                status, payload, headers = self._preflight(kind, req, key)
            else:
                status, payload, headers = self._execute(kind, req, key, role)
        except SocialError as exc:
            status, headers = exc.http, {}
            payload = {"status": exc.status, "error": str(exc), "dispatchAttempted": False, "verified": False,
                       **exc.extra}
            if "retryAfterSeconds" in exc.extra:
                headers = {"Retry-After": str(max(1, int(float(exc.extra["retryAfterSeconds"]) + 0.999)))}
        payload.setdefault("kind", kind)
        if req:
            payload.setdefault("mode", req["mode"])
        elif isinstance(body, dict) and body.get("mode") in MODES:
            payload.setdefault("mode", body["mode"])
        payload.setdefault("idempotencyKey", key or None)
        try:
            self.log(kind=kind, mode=payload.get("mode"), key=key or None, httpStatus=status,
                     status=payload.get("status"), stage=payload.get("stage"),
                     dispatchAttempted=payload.get("dispatchAttempted"),
                     requestSent=payload.get("requestSent"), inviteSubmitted=payload.get("inviteSubmitted"),
                     target=self._log_target(kind, req), replayed=payload.get("replayed"),
                     error=str(payload.get("error") or "")[:200] or None,
                     controlDump=payload.get("controlDump"), elapsedS=round(self.clock() - started, 1))
        except Exception:
            LOG.exception("social log failed")
        return status, payload, headers

    @staticmethod
    def _log_target(kind, req):
        if not req:
            return None
        if kind == "friendAdd":
            return f"{req['source']['chatId']}:{req['source']['localId']}"
        return {"group": req["groupId"], "members": [m["username"] for m in req["members"]]}

    def handle_get(self, path: str, query: dict) -> tuple:
        kind = SOCIAL_PATHS[path]
        key = str((query or {}).get("key") or "")
        if not KEY_RE.fullmatch(key):
            return 400, {"error": "key must be a 16-200 character idempotency key"}, {}
        record = self.store.get(key)
        if record is None or record["kind"] != kind:
            return 404, {"error": "no execute with this key", "idempotencyKey": key}, {}
        if record["status"] in ("requested", "indeterminate"):
            record = self._readback(kind, record)
        return 200, self._view(record), {}

    # ------------------------------------------------------------ gates
    def _common_gates(self, kind: str, req: dict, *, for_execute: bool) -> dict:
        lim = self.limits()
        unsafe = self.unsafe_state()
        if unsafe is not None:
            raise SocialError(423, "blocked", "SOCIAL_UNSAFE is set: a previous social UI run could not prove "
                              "the UI restored; check Weixin by hand, then clear it",
                              blockedBy="socialUnsafe", unsafe=unsafe)
        if self.admin is not None:
            own = self.admin.own_account_match()
            if own is not True:
                raise SocialError(423, "blocked", "logged-in account is not proven to be the owner",
                                  blockedBy="owner" if own is False else "ownerUnknown")
            paused = self.admin.writes_state()
            if paused.get("paused"):
                raise SocialError(423, "blocked", "writes are paused (WRITES_PAUSED)", blockedBy="writesPaused")
        if not self.connected():
            raise SocialError(503, "failed_retryable", "native Weixin UI session is unavailable",
                              stage="connection_preflight")
        if kind == "friendAdd":
            frozen = self.frozen_until()
            if frozen:
                raise SocialError(423, "blocked", f"friend requests are frozen until {frozen} "
                                  "(Weixin showed a rate warning)", blockedBy="socialFrozen")
            if not lim["friendAddEnabled"]:
                raise SocialError(403, "rejected", "friend requests are switched off (social-limits.json)",
                                  blockedBy="switch")
            if req["expectedNickname"] not in lim["friendAddAllowedNicknames"]:
                raise SocialError(403, "rejected", "expectedNickname is not on friendAddAllowedNicknames",
                                  blockedBy="allowList")
            src = f"{req['source']['chatId']}:{req['source']['localId']}"
            if src not in lim["friendAddAllowedSources"]:
                raise SocialError(403, "rejected", "the card source (chatId:localId) is not on "
                                  "friendAddAllowedSources", blockedBy="allowList")
            if req["verifyText"] not in lim["friendVerifyTexts"]:
                raise SocialError(403, "rejected", "verifyText is not on friendVerifyTexts", blockedBy="verifyText")
        else:
            base = self.picker_baseline()
            if not base["ok"]:
                raise SocialError(423, "blocked", base["reason"], blockedBy="pickerBaseline",
                                  pickerBaseline={k: v for k, v in base.items() if k != "toggles"})
            if not lim["groupInviteEnabled"]:
                raise SocialError(403, "rejected", "group invites are switched off (social-limits.json)",
                                  blockedBy="switch")
            if req["groupId"] not in lim["groupInviteAllowedGroups"]:
                raise SocialError(403, "rejected", "groupId is not on groupInviteAllowedGroups", blockedBy="allowList")
            missing = [m["username"] for m in req["members"] if m["username"] not in lim["groupInviteAllowedMembers"]]
            if missing:
                raise SocialError(403, "rejected", "members are not on groupInviteAllowedMembers",
                                  blockedBy="allowList", notAllowed=[mask(u) for u in missing])
            if len(req["members"]) > lim["groupInviteMaxMembersPerOp"]:
                raise SocialError(403, "rejected", "too many members for one invite", blockedBy="limit")
            if for_execute:
                gate = self.watch_gate(req)
                if gate["ackRequired"] and not gate["ackOk"]:
                    raise SocialError(403, "rejected",
                                      "this group is answered by an auto-reply watch; confirm the watch ignores "
                                      "these members and send watchAck.ignoresMembers naming exactly them",
                                      blockedBy="watchAck", watchGate=gate)
        return lim

    def picker_baseline(self) -> dict:
        return read_picker_baseline(self.state)

    def _baseline_payload(self) -> dict:
        base = self.picker_baseline()
        if not base["ok"]:
            raise SocialError(423, "blocked", base["reason"], blockedBy="pickerBaseline",
                              pickerBaseline={k: v for k, v in base.items() if k != "toggles"})
        return {"reachedPicker": True, "weixinBuild": base["baselineBuild"], "toggles": base["toggles"]}

    def watch_gate(self, req: dict) -> dict:
        watched = self.watched()
        entry = watched["groups"].get(req["groupId"])
        registered = entry is not None or bool(watched["failClosed"])
        wanted = sorted(m["username"] for m in req["members"])
        ack = (req.get("watchAck") or {}).get("ignoresMembers")
        return {"registered": registered, "watchers": (entry or {}).get("watchers", []),
                "failClosed": bool(watched["failClosed"]), "ackRequired": registered,
                "ackOk": (not registered) or (ack is not None and sorted(ack) == wanted),
                "fileState": watched["fileState"]}

    # ------------------------------------------------------------ plan
    def _plan(self, kind: str, req: dict, key: str) -> tuple:
        lim = self.limits()
        payload = {"kind": kind, "request": req, "limits": {
            "groupInviteMaxGroupSize": lim["groupInviteMaxGroupSize"],
            "groupInviteMaxMembersPerOp": lim["groupInviteMaxMembersPerOp"]}}
        try:
            plan = self.run_worker("social_plan", payload, timeout=WORKER_TIMEOUT_S["plan"],
                                   priority="read", lock_wait=READ_LOCK_WAIT_S)
        except Exception as exc:
            details = getattr(exc, "details", {}) or {}
            if details.get("stage") in ("validation",) or "ValueError" in str(exc):
                raise SocialError(422, "rejected", f"plan refused: {exc}", stage="plan")
            raise SocialError(503, "failed_retryable", f"plan worker failed: {exc}", stage="plan")
        if not isinstance(plan, dict):
            raise SocialError(503, "failed_retryable", "plan worker returned no object", stage="plan")
        gates = self._gate_view(kind, req, lim)
        out = {"status": "planned", "mode": "plan", "dispatchAttempted": False, "verified": False,
               "plan": plan, "gates": gates, "commandText": command_text(kind, req),
               "wouldDo": self._would_do(kind, req, plan), "requestBudgetSeconds": request_budget_seconds("execute")}
        if kind == "groupInvite":
            out["watchGate"] = self.watch_gate(req)
        if plan.get("refused"):
            out["planRefused"] = plan["refused"]
        if plan.get("alreadyDone"):
            out["alreadyDone"] = True
        return 200, out, {}

    def _gate_view(self, kind: str, req: dict, lim: dict) -> dict:
        view = {"unsafe": self.unsafe_state() is not None, "frozenUntil": self.frozen_until(),
                "limitsFile": lim["fileState"], "expired": lim["expired"]}
        if self.admin is not None:
            try:
                view["ownAccountMatch"] = self.admin.own_account_match()
                view["writesPaused"] = bool(self.admin.writes_state().get("paused"))
            except Exception:
                view["ownAccountMatch"] = None
        if kind == "friendAdd":
            src = f"{req['source']['chatId']}:{req['source']['localId']}"
            view.update(enabled=lim["friendAddEnabled"],
                        nicknameAllowed=req["expectedNickname"] in lim["friendAddAllowedNicknames"],
                        sourceAllowed=src in lim["friendAddAllowedSources"],
                        verifyTextAllowed=req["verifyText"] in lim["friendVerifyTexts"],
                        permission=req["permission"] or lim["friendPermissionDefault"])
        else:
            base = self.picker_baseline()
            view["pickerBaseline"] = {k: v for k, v in base.items() if k != "toggles"}
            view.update(enabled=lim["groupInviteEnabled"], groupAllowed=req["groupId"] in lim["groupInviteAllowedGroups"],
                        membersAllowed=all(m["username"] in lim["groupInviteAllowedMembers"] for m in req["members"]))
        with self.store.tx() as db:
            view["quota"] = self._quota_view(db, kind, lim)
        return view

    def _would_do(self, kind: str, req: dict, plan: dict) -> str:
        if kind == "friendAdd":
            return (f"打开和 {req['source']['chatId']} 的私聊，点第 {req['source']['localId']} 条消息的名片"
                    f"「{req['expectedNickname']}」，在资料卡上点「添加到通讯录」，验证语填「{req['verifyText']}」，"
                    f"权限按「{req['permission'] or self.limits()['friendPermissionDefault']}」，点确定发出好友申请。")
        names = "、".join(m["expectedName"] for m in req["members"])
        return (f"打开群「{req['expectedGroupName']}」，点「聊天信息」→「添加」，在选人框里逐个搜索并勾选 {names}，"
                "确认「分享聊天记录」类开关没勾，然后点「完成」。")

    # ------------------------------------------------------------ preflight
    def _preflight(self, kind: str, req: dict, key: str) -> tuple:
        if not KEY_RE.fullmatch(key or ""):
            raise SocialError(400, "rejected", "A 16 to 200 character Idempotency-Key is required")
        lim = self._common_gates(kind, req, for_execute=False)
        baseline = self._baseline_payload() if kind == "groupInvite" else None
        if not self._ui_lock.acquire(timeout=1.0):
            raise SocialError(409, "targetBusy", "another social UI request is running")
        try:
            self._take_preflight_slot(key, lim)
            payload = {"kind": kind, "request": req, "mode": "preflight",
                       "ownerIdleSeconds": lim["ownerIdleSeconds"],
                       "stepBudgetSeconds": worker_step_budget_seconds("preflight"),
                       "workerTimeoutSeconds": WORKER_TIMEOUT_S["preflight"],
                       "executeTimeoutSeconds": WORKER_TIMEOUT_S["execute"],
                       "permission": (req.get("permission") or lim["friendPermissionDefault"]) if kind == "friendAdd" else None,
                       "limits": {"groupInviteMaxGroupSize": lim["groupInviteMaxGroupSize"]}}
            if kind == "groupInvite":
                payload["pickerBaseline"] = baseline
            result = self._ui_worker("social_preflight", payload, "preflight", key)
            result.setdefault("dispatchAttempted", False)
            status = result.get("status") or "unsafe_state"
            if status == "unsafe_state" and not result.get("socialUnsafe"):
                self.mark_unsafe(key, result.get("stage"), result.get("unsafeChecks") or [], result.get("error"))
            http = STATUS_HTTP.get(status) or int(result.get("httpStatus") or 422)
            out = dict(result, status=status, mode="preflight")
            return http, out, {}
        finally:
            self._ui_lock.release()

    def _take_preflight_slot(self, key: str, lim: dict) -> None:
        now = self.clock()
        with self._lock, self.store.tx(immediate=True) as db:
            day = london_day(now)
            used = db.execute("SELECT COUNT(*) FROM slots WHERE klass='preflight' AND day=?", (day,)).fetchone()[0]
            if used >= lim["preflightDailyLimit"]:
                raise SocialError(429, "limited", f"daily preflight limit reached ({used}/{lim['preflightDailyLimit']})",
                                  retryAfterSeconds=round(seconds_until_london_midnight(now), 1), blockedBy="rateLimit")
            last = db.execute("SELECT MAX(created_ts) FROM slots WHERE klass='preflight'").fetchone()[0]
            gap = lim["preflightMinIntervalSeconds"]
            if last is not None and now - float(last) < gap:
                raise SocialError(429, "limited", f"preflights must be at least {gap} s apart",
                                  retryAfterSeconds=round(gap - (now - float(last)), 1), blockedBy="rateLimit")
            db.execute("INSERT INTO slots(key,klass,day,status,created_ts) VALUES(?,?,?,?,?)",
                       (key, "preflight", day, "consumed", now))

    # ------------------------------------------------------------ execute
    def _execute(self, kind: str, req: dict, key: str, role) -> tuple:
        if not KEY_RE.fullmatch(key or ""):
            raise SocialError(400, "rejected", "A 16 to 200 character Idempotency-Key is required")
        rhash = request_hash(kind, req)
        replay = self._peek_replay(key, kind, rhash)
        if replay is not None:
            return replay
        lim = self._common_gates(kind, req, for_execute=True)
        # read once, before any claim is taken: a refusal here leaves no trace
        baseline = self._baseline_payload() if kind == "groupInvite" else None
        target = admin_target(kind, req)
        if self.admin is not None:
            blocked = self.admin.gate(kind, target, key, {"userCommandSeq": req["userCommandSeq"]}, role=role)
            if blocked is not None:
                status, payload, headers = blocked
                raise SocialError(status, payload.get("status") or "blocked", payload.get("error") or "blocked",
                                  **{k: v for k, v in payload.items() if k not in ("status", "error")})
        claimed = False
        result, http = None, 503
        try:
            if self.admin is not None:
                ok, reason = self.admin.claim_command(req["userCommandSeq"], key, target)
                if not ok:
                    raise SocialError(403, "rejected", reason, blockedBy="userCommand", stage="user_command")
                claimed = True
            if not self._ui_lock.acquire(timeout=1.0):
                raise SocialError(409, "targetBusy", "another social UI request is running")
            try:
                prior = self._begin(key, kind, req, rhash, lim)
                http, result = self._run_execute(kind, req, key, lim, prior, baseline)
            finally:
                self._ui_lock.release()
            return http, result, {}
        except SocialError as exc:
            http = exc.http
            result = {"status": exc.status, "error": str(exc), "dispatchAttempted": False, **exc.extra}
            raise
        finally:
            res = result if isinstance(result, dict) else {}
            if self.admin is not None:
                try:
                    self.admin.complete(kind, target, key, http, res, role=role)
                except Exception:
                    LOG.exception("admin.complete failed for social %s", kind)
                if claimed:
                    try:
                        used = bool(res.get("verified")) or res.get("dispatchAttempted") is not False
                        self.admin.finish_command(req["userCommandSeq"], key, used=used)
                    except Exception:
                        LOG.exception("command claim bookkeeping failed")

    def _peek_replay(self, key: str, kind: str, rhash: str):
        record = self.store.get(key)
        if record is None:
            return None
        if record["kind"] != kind or record["request_hash"] != rhash:
            raise SocialError(409, "key_conflict", "Idempotency key was already used for a different request")
        if record["status"] in RETRYABLE:
            return None  # _begin decides whether one more attempt is allowed
        if record["status"] == "in_progress":
            raise SocialError(409, "targetBusy", "this key is still in progress")
        view = self._view(record)
        view["replayed"] = True
        return STATUS_HTTP.get(record["status"], 200), view, {}

    def _quota_view(self, db, kind: str, lim: dict) -> dict:
        now = self.clock()
        day = london_day(now)
        klass = kind
        daily = lim["friendAddDailyLimit"] if kind == "friendAdd" else lim["groupInviteDailyLimit"]
        used = db.execute("SELECT COUNT(*) FROM slots WHERE klass=? AND day=? AND status IN ('reserved','consumed')",
                          (klass, day)).fetchone()[0]
        pre = db.execute("SELECT COUNT(*) FROM slots WHERE klass='preflight' AND day=?", (day,)).fetchone()[0]
        return {"day": day, "used": used, "daily": daily, "preflightUsed": pre,
                "preflightDaily": lim["preflightDailyLimit"]}

    def _begin(self, key: str, kind: str, req: dict, rhash: str, lim: dict) -> None:
        """One IMMEDIATE transaction: key, attempts, object claims, rate slot."""
        now = self.clock()
        targets = object_targets(kind, req)
        with self._lock, self.store.tx(immediate=True) as db:
            row = db.execute("SELECT * FROM ops WHERE key=?", (key,)).fetchone()
            attempts = 1
            prior = None if row is None else row["status"]
            if row is not None:
                if row["request_hash"] != rhash or row["kind"] != kind:
                    raise SocialError(409, "key_conflict", "Idempotency key was already used for a different request")
                if row["status"] not in RETRYABLE:
                    raise SocialError(409, "targetBusy", f"this key is {row['status']}")
                attempts = int(row["attempts"] or 1) + 1
                if attempts > lim["maxAttemptsPerKey"]:
                    raise SocialError(409, "alreadyDone", f"this key already used its {lim['maxAttemptsPerKey']} attempts")
                if row["dispatch_attempted"] and row["command_seq"] == req["userCommandSeq"]:
                    # the UI was touched under that command: a retry needs a fresh hand-typed one
                    raise SocialError(403, "rejected", "a retry after the UI was touched needs a new hand-typed "
                                      "command (this one was already used)", blockedBy="userCommand")
            # stale in_progress claims of other keys turn indeterminate (still blocking)
            db.execute("UPDATE targets SET status='indeterminate', updated_ts=? WHERE status='in_progress' "
                       "AND updated_ts < ?", (now, now - IN_PROGRESS_STALE_S))
            db.execute("UPDATE ops SET status='indeterminate', updated_ts=? WHERE status='in_progress' "
                       "AND updated_ts < ?", (now, now - IN_PROGRESS_STALE_S))
            cooldown = lim["friendAddSameTargetCooldownHours"] * 3600
            for target in targets:
                hit = db.execute("SELECT key, status, request_sent, updated_ts FROM targets WHERE target=?",
                                 (target,)).fetchone()
                if hit is None or hit["key"] == key:
                    continue
                status = hit["status"]
                if status == "requested" and kind == "friendAdd" and now - float(hit["updated_ts"]) >= cooldown:
                    continue  # the 24 h cooldown of an unanswered request has passed
                if status in BLOCKING_TARGET_STATES:
                    code = "alreadyDone" if status == "verified" else (
                        "cooldown" if status == "requested" else "targetBusy")
                    raise SocialError(409, code, f"{target.split(':')[0]} target is {status} under another key",
                                      targetStatus=status, otherKey=hit["key"])
            # rate slot (refunded when nothing was sent)
            klass = kind
            daily = lim["friendAddDailyLimit"] if kind == "friendAdd" else lim["groupInviteDailyLimit"]
            gap = lim["friendAddMinIntervalSeconds"] if kind == "friendAdd" else lim["groupInviteMinIntervalSeconds"]
            day = london_day(now)
            used = db.execute("SELECT COUNT(*) FROM slots WHERE klass=? AND day=? AND status IN ('reserved','consumed')",
                              (klass, day)).fetchone()[0]
            if used >= daily:
                raise SocialError(429, "limited", f"daily {kind} limit reached ({used}/{daily})",
                                  retryAfterSeconds=round(seconds_until_london_midnight(now), 1), blockedBy="rateLimit")
            # the interval also counts attempts that touched the UI but sent nothing ('touched')
            last = db.execute("SELECT MAX(COALESCE(completed_ts, created_ts)) FROM slots WHERE klass=? "
                              "AND status IN ('reserved','consumed','touched')", (klass,)).fetchone()[0]
            if last is not None and now - float(last) < gap:
                raise SocialError(429, "limited", f"{kind} requests must be at least {gap} s apart",
                                  retryAfterSeconds=round(gap - (now - float(last)), 1), blockedBy="rateLimit")
            db.execute("INSERT INTO slots(key,klass,day,status,created_ts) VALUES(?,?,?,?,?)",
                       (key, klass, day, "reserved", now))
            for target in targets:
                db.execute("INSERT INTO targets(target,kind,key,status,request_sent,updated_ts) VALUES(?,?,?,?,NULL,?) "
                           "ON CONFLICT(target) DO UPDATE SET kind=excluded.kind, key=excluded.key, "
                           "status='in_progress', request_sent=NULL, updated_ts=excluded.updated_ts",
                           (target, kind, key, "in_progress", now))
            stored = {k: v for k, v in req.items() if k != "userCommandSeq"}
            if row is None:
                db.execute("INSERT INTO ops(key,kind,mode,request_hash,status,attempts,command_seq,targets_json,"
                           "request_json,created_ts,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (key, kind, "execute", rhash, "in_progress", attempts, req["userCommandSeq"],
                            json.dumps(targets, ensure_ascii=False), json.dumps(stored, ensure_ascii=False), now, now))
            else:
                db.execute("UPDATE ops SET status='in_progress', attempts=?, command_seq=?, updated_ts=? WHERE key=?",
                           (attempts, req["userCommandSeq"], now, key))
        return prior

    def _undo_begin(self, key: str, kind: str, prior) -> None:
        """A refusal inside the worker before any UI action: as if the attempt never ran."""
        now = self.clock()
        with self._lock, self.store.tx(immediate=True) as db:
            db.execute("DELETE FROM slots WHERE key=? AND klass=? AND status='reserved'", (key, kind))
            db.execute("DELETE FROM targets WHERE key=?", (key,))
            if prior is None:
                db.execute("DELETE FROM ops WHERE key=?", (key,))
            else:
                db.execute("UPDATE ops SET status=?, attempts=MAX(1, attempts-1), updated_ts=? WHERE key=?",
                           (prior, now, key))

    def _finish(self, key: str, kind: str, status: str, result: dict) -> dict:
        now = self.clock()
        dispatch = result.get("dispatchAttempted")
        sent = result.get("requestSent") if kind == "friendAdd" else result.get("inviteSubmitted")
        target_status = {"verified": "verified", "requested": "requested", "indeterminate": "indeterminate",
                         "unsafe_state": "unsafe"}.get(status)
        if status in NOTHING_SENT:
            target_status = None
        if dispatch is False:
            slot_status = "released"
        elif status in NOTHING_SENT:
            slot_status = "touched"      # no daily quota, but the min interval still applies
        else:
            slot_status = "consumed"
        keep = {k: v for k, v in result.items() if k not in ("snapshot",)}
        with self._lock, self.store.tx(immediate=True) as db:
            db.execute("UPDATE slots SET status=?, completed_ts=? WHERE key=? AND klass=? AND status='reserved'",
                       (slot_status, now, key, kind))
            if target_status is None:
                db.execute("DELETE FROM targets WHERE key=?", (key,))
            else:
                db.execute("UPDATE targets SET status=?, request_sent=?, updated_ts=? WHERE key=?",
                           (target_status, None if sent is None else int(bool(sent)), now, key))
            db.execute("UPDATE ops SET status=?, dispatch_attempted=?, request_sent=?, result_json=?, "
                       "readback_json=COALESCE(?, readback_json), updated_ts=? WHERE key=?",
                       (status, None if dispatch is None else int(bool(dispatch)),
                        None if sent is None else int(bool(sent)),
                        json.dumps(keep, ensure_ascii=False, default=str),
                        json.dumps(result.get("snapshot"), ensure_ascii=False) if result.get("snapshot") else None,
                        now, key))
            row = db.execute("SELECT * FROM ops WHERE key=?", (key,)).fetchone()
        return dict(row)

    def _run_execute(self, kind: str, req: dict, key: str, lim: dict, prior=None, baseline=None) -> tuple:
        payload = {"kind": kind, "request": req, "mode": "execute",
                   "commandSeq": req["userCommandSeq"], "commandMaxAgeSeconds": lim["commandMaxAgeSeconds"],
                   "commandText": command_text(kind, req),
                   "ownerIdleSeconds": lim["ownerIdleSeconds"],
                   "stepBudgetSeconds": worker_step_budget_seconds("execute"),
                   "workerTimeoutSeconds": WORKER_TIMEOUT_S["execute"],
                   "executeTimeoutSeconds": WORKER_TIMEOUT_S["execute"],
                   "permission": (req.get("permission") or lim["friendPermissionDefault"]) if kind == "friendAdd" else None,
                   "limits": {"groupInviteMaxGroupSize": lim["groupInviteMaxGroupSize"]}}
        if kind == "groupInvite":
            payload["pickerBaseline"] = baseline
        result = self._ui_worker("social_execute", payload, "execute", key)
        status = result.get("status") or "indeterminate"
        if status in ("rejected", "blocked") and result.get("dispatchAttempted") is False:
            # refused inside the worker before any UI action (command, card, owner busy …):
            # nothing is recorded against the key, the claims and the slot.
            self._undo_begin(key, kind, prior)
            out = dict(result, replayed=False, verified=False)
            out.setdefault("idempotencyKey", key)
            return int(result.get("httpStatus") or (423 if status == "blocked" else 422)), out
        http = STATUS_HTTP.get(status, 200)
        if status == "unsafe_state" and not result.get("socialUnsafe"):
            self.mark_unsafe(key, result.get("stage"), result.get("unsafeChecks") or [], result.get("error"))
        if result.get("rateWarning") and kind == "friendAdd":
            self.freeze_friend_adds(str(result.get("rateWarning")))
        record = self._finish(key, kind, status, result)
        view = self._view(record)
        for extra in ("controlDump", "plan", "timings", "checks", "stage", "error", "httpStatus", "readbackPending"):
            if extra in result and extra not in view:
                view[extra] = result[extra]
        view["replayed"] = False
        return http, view

    # ------------------------------------------------------------ worker runs
    def _ui_worker(self, op: str, payload: dict, mode: str, key: str) -> dict:
        """Run a UI worker; on a killed worker clean up popups and set SOCIAL_UNSAFE."""
        try:
            result = self.run_worker(op, payload, timeout=WORKER_TIMEOUT_S[mode], priority="ui",
                                     lock_wait=UI_LOCK_WAIT_S)
        except Exception as exc:
            details = dict(getattr(exc, "details", {}) or {})
            attempted = details.get("dispatchAttempted", None)
            stage = details.get("stage") or "worker"
            if attempted is False:
                return {"status": "failed_retryable", "dispatchAttempted": False, "stage": stage,
                        "error": str(exc)[:300], "verified": False}
            # worker timed out / died: the UI may still show a dialog
            cleanup = self._cleanup_after_kill(key)
            self.mark_unsafe(key, stage, ["workerKilled"], str(exc))
            return {"status": "unsafe_state" if mode == "preflight" else "indeterminate",
                    "dispatchAttempted": None if mode == "execute" else False, "stage": stage,
                    "error": f"{exc}"[:300], "cleanup": cleanup, "verified": False, "socialUnsafe": True}
        if not isinstance(result, dict):
            return {"status": "indeterminate", "dispatchAttempted": None, "error": "worker returned no object"}
        return result

    def _cleanup_after_kill(self, key: str) -> dict:
        try:
            return self.run_worker("social_cleanup", {"key": key}, timeout=CLEANUP_TIMEOUT_S, priority="ui",
                                   lock_wait=CLEANUP_LOCK_WAIT_S) or {}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}

    # ------------------------------------------------------------ readback (GET)
    def _readback(self, kind: str, record: dict) -> dict:
        try:
            request = json.loads(record.get("request_json") or "{}")
            snapshot = json.loads(record.get("readback_json") or "null")
            result = self.run_worker("social_readback", {"kind": kind, "request": request, "snapshot": snapshot,
                                                         "status": record["status"]},
                                     timeout=WORKER_TIMEOUT_S["readback"], priority="read", lock_wait=READ_LOCK_WAIT_S)
        except Exception as exc:
            record = dict(record)
            record["readbackError"] = f"{type(exc).__name__}: {exc}"[:200]
            return record
        if isinstance(result, dict) and result.get("verified"):
            now = self.clock()
            prior = json.loads(record.get("result_json") or "{}")
            prior.update({k: v for k, v in result.items() if k in ("friendWxid", "added", "readback", "verifiedBy")})
            prior["verified"] = True
            with self._lock, self.store.tx(immediate=True) as db:
                db.execute("UPDATE ops SET status='verified', result_json=?, updated_ts=? WHERE key=?",
                           (json.dumps(prior, ensure_ascii=False, default=str), now, record["key"]))
                db.execute("UPDATE targets SET status='verified', updated_ts=? WHERE key=?", (now, record["key"]))
                row = db.execute("SELECT * FROM ops WHERE key=?", (record["key"],)).fetchone()
            self._audit("social_verified", key=record["key"], kind=kind)
            return dict(row)
        record = dict(record)
        record["lastReadback"] = result
        return record

    # ------------------------------------------------------------ views
    @staticmethod
    def _view(record: dict) -> dict:
        result = json.loads(record.get("result_json") or "{}") if record.get("result_json") else {}
        view = {k: v for k, v in result.items()}
        view.update({
            "idempotencyKey": record["key"], "kind": record["kind"], "mode": record.get("mode"),
            "status": record["status"],
            "dispatchAttempted": None if record.get("dispatch_attempted") is None else bool(record["dispatch_attempted"]),
            "attempts": record.get("attempts"), "createdAt": utc_iso(record["created_ts"]),
            "updatedAt": utc_iso(record["updated_ts"]), "verified": record["status"] == "verified",
        })
        sent = record.get("request_sent")
        if record["kind"] == "friendAdd":
            view["requestSent"] = None if sent is None else bool(sent)
        else:
            view["inviteSubmitted"] = None if sent is None else bool(sent)
        for extra in ("lastReadback", "readbackError"):
            if record.get(extra) is not None:
                view[extra] = record[extra]
        return view

    # ------------------------------------------------------------ manual release
    def release(self, key: str, reason: str) -> dict:
        if not reason or len(reason) > 200:
            raise ValueError("--reason is required (<=200 chars)")
        now = self.clock()
        with self._lock, self.store.tx(immediate=True) as db:
            n = db.execute("DELETE FROM targets WHERE key=?", (key,)).rowcount
            db.execute("UPDATE ops SET status=CASE WHEN status IN ('in_progress','indeterminate','unsafe_state') "
                       "THEN 'released' ELSE status END, updated_ts=? WHERE key=?", (now, key))
            db.execute("INSERT INTO releases(ts,key,reason) VALUES(?,?,?)", (now, key, reason))
        self._audit("social_released", key=key, reason=reason[:120], targets=n)
        self.log(event="release", key=key, reason=reason[:200], targets=n)
        return {"key": key, "targetsReleased": n}

    def clear_unsafe(self, reason: str) -> dict:
        if not reason or len(reason) > 200:
            raise ValueError("--reason is required (<=200 chars)")
        prior = self.unsafe_state()
        try:
            self.unsafe_path.unlink()
        except FileNotFoundError:
            pass
        self._audit("social_unsafe_cleared", reason=reason[:120])
        self.log(event="clear_unsafe", reason=reason[:200], prior=prior)
        return {"cleared": prior is not None, "prior": prior}


def _cli(argv=None) -> int:
    parser = argparse.ArgumentParser(description="agentx_social maintenance (run on the gateway host)")
    parser.add_argument("--home", default=os.environ.get("WECHAT_GATEWAY_HOME",
                                                         str(Path(__file__).resolve().parent.parent)))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--release", metavar="KEY", help="release the object claims of one key (after a manual check)")
    group.add_argument("--clear-unsafe", action="store_true", help="remove state/SOCIAL_UNSAFE (after checking Weixin)")
    group.add_argument("--show", metavar="KEY")
    parser.add_argument("--reason", default="")
    args = parser.parse_args(argv)
    service = SocialService(args.home, run_worker=lambda *a, **k: None)
    if args.release:
        print(json.dumps(service.release(args.release, args.reason), ensure_ascii=False))
    elif args.clear_unsafe:
        print(json.dumps(service.clear_unsafe(args.reason), ensure_ascii=False))
    else:
        record = service.store.get(args.show)
        print(json.dumps(service._view(record) if record else None, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
