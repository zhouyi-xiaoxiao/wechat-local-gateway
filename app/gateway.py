#!/usr/bin/env python3
"""Local-only WeChat 4.x REST gateway backed by the user's xwechat_files profile."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import uuid
import ctypes
from contextlib import contextmanager
from contextlib import nullcontext as contextlib_nullcontext
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import psutil


APP_VERSION = "2.3.0"
BRIDGE_VERSION = "wechatauto-replica/1.1.9"
OUTBOUND_PENDING_STALE_SECONDS = 300
# P1 2026-11-09: no longer a pin.  The running build is discovered from the
# mapped <InstallDir>\<version>\Weixin.dll (see GatewayState._find_exact_weixin);
# this is only the last build the old pinned code knew, used to seed
# previousBuild the first time state/weixin-build.json is written.
EXPECTED_WECHAT_VERSION = "4.1.15.13"
LEGACY_PINNED_WECHAT_BUILD = EXPECTED_WECHAT_VERSION
DEFAULT_HOME = Path(__file__).resolve().parent.parent
RUNTIME_HOME = Path(os.environ.get("WECHAT_GATEWAY_HOME", DEFAULT_HOME)).resolve()
CONFIG_PATH = RUNTIME_HOME / "config.json"
FILE_SEND_ROOT = RUNTIME_HOME / "native-files" / "uploads"
FILE_SEND_MAX_BYTES = 50 * 1024 * 1024
FILE_UPLOAD_BODY_MAX_BYTES = 70_000_000
FILE_SEND_EXTENSIONS = frozenset({"pdf", "zip", "docx", "xlsx", "pptx", "txt", "csv", "md"})
FILE_SEND_IMAGE_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp"})
FILE_UPLOAD_PATHS = frozenset({"/v1/messages/file", "/v1/messages/image"})
FILE_STAGE_STALE_SECONDS = 3600
WINDOWS_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


class PayloadTooLargeError(Exception):
    """Raised when an HTTP request body exceeds the route size limit."""
API_KEY_PATH = RUNTIME_HOME / "api-key.txt"
READ_API_KEY_PATH = RUNTIME_HOME / "read-api-key.txt"
ARCHIVE_PATH = RUNTIME_HOME / "state" / "wechat-archive.sqlite3"
LOG_PATH = RUNTIME_HOME / "logs" / "gateway.log"
WORKER_PATH = Path(__file__).resolve().parent / "bridge_worker.py"
RESULT_PREFIX = "__WECHAT_GATEWAY_RESULT__="
DEFAULT_WEIXIN_EXE = Path(r"C:\Program Files\Tencent\Weixin\Weixin.exe")
# Historical reference only (P1 2026-11-09): matching no longer uses this path.
DEFAULT_WEIXIN_DLL = Path(r"C:\Program Files\Tencent\Weixin\4.1.15.13\Weixin.dll")
WEIXIN_DLL_NAME = "weixin.dll"
WEIXIN_VERSION_DIR_RE = re.compile(r"\d{1,5}(?:\.\d{1,5}){1,3}")
WEIXIN_BUILD_PATH = RUNTIME_HOME / "state" / "weixin-build.json"
SELFTEST_PATH = RUNTIME_HOME / "state" / "selftest.json"
# Review fix 2026-11-09: weixin-build.json carries checkedAt/live and is
# rewritten at least this often so readers can tell a stale record.
WEIXIN_BUILD_REFRESH_SECONDS = 300
# Review fix 2026-11-09: consecutive ocr-fallback probes before a connected
# gateway is downgraded (one slow UIA attach must not flip the phase).
OCR_FALLBACK_DOWNGRADE_PROBES = 2
SELFTEST_FEATURES = (
    "reads.contacts", "reads.history", "reads.search", "reads.media", "reads.attachments",
    "reads.events", "db.keys", "ui.attach", "ui.navigate", "send.text", "send.file",
    "send.group_preflight", "pin", "mute", "remark", "labels", "phone", "create_label",
    "send_at", "official_star", "create_group",
)
# Window self-heal (P1 2026-11-09): window messages only, never keyboard/Esc.
MAIN_WINDOW_TITLES = ("微信", "Weixin")
MAIN_WINDOW_CLASS_RE = re.compile(r"mmui::MainWindow|Qt\d+QWindowIcon")
MAIN_WINDOW_MIN_SIZE = (500, 400)
SW_SHOWNOACTIVATE = 4
SW_SHOWMINNOACTIVE = 7
SELF_HEAL_SHOW_COMMANDS = {"showminnoactive": SW_SHOWMINNOACTIVE, "shownoactivate": SW_SHOWNOACTIVATE}
SELF_HEAL_MIN_INTERVAL_SECONDS = 600
SELF_HEAL_OUTCOME_SECONDS = 60
NATIVE_UI_REASONS = {
    "window_unavailable": "no visible Weixin window: the main window is hidden (tray) or on another desktop",
    "ocr_fallback": "UIA could not attach to mmui::MainWindow; only screenshot OCR saw the window, "
                    "so every UI write would fail at uia_attach",
    "awaiting_scan": "Weixin shows its login window",
    "unknown": "a Weixin window is visible but neither UIA nor OCR recognised it",
    "not_running": "Weixin is not running",
}

for directory in (RUNTIME_HOME, ARCHIVE_PATH.parent, LOG_PATH.parent):
    directory.mkdir(parents=True, exist_ok=True)

class _SafeRotatingFileHandler(RotatingFileHandler):
    """Windows-safe RotatingFileHandler: skips rollover if another process holds the log."""

    def doRollover(self):
        try:
            super().doRollover()
        except PermissionError:
            if self.stream is None:
                self.stream = self._open()


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(threadName)s %(message)s",
    handlers=[_SafeRotatingFileHandler(LOG_PATH, maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8", delay=True)],
)
LOG = logging.getLogger("wechat-gateway")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_text(value: str) -> str:
    return str(value).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


def canonical_text_bytes(value: str) -> tuple[str, bytes]:
    text = canonical_text(value)
    raw = text.encode("utf-8", "strict")
    if raw.decode("utf-8", "strict") != text:
        raise ValueError("text failed strict UTF-8 round-trip")
    return text, raw


def _has_valid_image_magic(ext: str, raw: bytes) -> bool:
    if ext == "png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in ("jpg", "jpeg"):
        return raw.startswith(b"\xff\xd8\xff")
    if ext == "gif":
        return raw.startswith((b"GIF87a", b"GIF89a"))
    if ext == "webp":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    if ext == "bmp":
        return raw.startswith(b"BM")
    return False


def _sweep_stale_api_uploads(max_age_seconds: int = FILE_STAGE_STALE_SECONDS) -> None:
    try:
        api_root = FILE_SEND_ROOT / "api"
        if not api_root.is_dir():
            return
        cutoff = time.time() - max_age_seconds
        for child in api_root.iterdir():
            try:
                if child.is_dir() and child.stat().st_mtime < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        pass


def file_request_digest(file_name: str, file_sha256: str) -> str:
    return hashlib.sha256(
        f"file\0{file_name}\0{str(file_sha256).casefold()}".encode("utf-8", "strict")
    ).hexdigest()


def validate_file_send_inputs(
    receiver: str,
    file_name: str,
    content_base64: str,
    idempotency_key: str,
    expected_sha256: str | None,
    *,
    image_only: bool = False,
) -> tuple[str, bytes, str, str]:
    if not re.fullmatch(r"[A-Za-z0-9_@.:-]{3,160}", receiver):
        raise ValueError("Receiver must be one exact wxid or chatroom id")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{16,200}", idempotency_key or ""):
        raise ValueError("A 16 to 200 character idempotency key is required")
    if not isinstance(file_name, str):
        raise ValueError("fileName is required")
    name = file_name
    ext = Path(name).suffix.lower().lstrip(".")
    allowed = FILE_SEND_IMAGE_EXTENSIONS if image_only else (FILE_SEND_EXTENSIONS | FILE_SEND_IMAGE_EXTENSIONS)
    stem = name.split(".", 1)[0].rstrip(" .").casefold()
    if (
        not name
        or len(name) > 120
        or name.startswith(".")
        or name != name.strip()
        or name[-1:] == "."
        or "%" in name
        or stem in WINDOWS_RESERVED_STEMS
        or re.search(r'[\x00-\x1f\x7f<>:"/\\|?*]', name)
        or ext not in allowed
    ):
        kind_label = "image" if image_only else "file or image"
        raise ValueError(f"Unsupported {kind_label} name or extension (allowed: {', '.join(sorted(allowed))})")
    if not isinstance(content_base64, str) or not content_base64.strip():
        raise ValueError("contentBase64 is required")
    compact_b64 = re.sub(r"\s+", "", content_base64)
    try:
        raw = base64.b64decode(compact_b64, validate=True)
    except Exception as exc:
        raise ValueError("contentBase64 must be valid base64") from exc
    if not 0 < len(raw) <= FILE_SEND_MAX_BYTES:
        raise ValueError(f"File size must be between 1 and {FILE_SEND_MAX_BYTES} bytes")
    if image_only and not _has_valid_image_magic(ext, raw):
        raise ValueError(f"Decoded bytes do not match a valid {ext.upper()} image header")
    digest = hashlib.sha256(raw).hexdigest()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256 or ""):
        raise ValueError("X-File-SHA256 (or fileSha256/sha256) is required for file integrity verification")
    if not secrets.compare_digest(digest, str(expected_sha256).casefold()):
        raise ValueError("X-File-SHA256 does not match the decoded file bytes")
    return name, raw, digest, file_request_digest(name, digest)


def text_sha256(value: str) -> str:
    _, raw = canonical_text_bytes(value)
    return hashlib.sha256(raw).hexdigest()


# msgtext-newline-guard v2 (2026-11-30): literal "\n" (backslash + n) in a send
# body that has no real line break is restored to a newline before it reaches
# Weixin. The rule is NOT kept here: it is loaded from the shared msgtext.py
# (the Mac ~/.local/lib/msgtext rule library). Lookup order: env MSGTEXT_PY ->
# msgtext.py next to this gateway.py -> ~/.local/lib/msgtext/msgtext.py
# (%USERPROFILE%\.local\lib\msgtext\msgtext.py on Windows). A changed mtime
# reloads it; a missing or broken file is retried after 60 seconds. Opt-outs:
# JSON "rawText": true, header X-Msgtext-Raw: 1, process env MSGTEXT_RAW=1.
# Any failure sends the text unchanged.
MSGTEXT_RETRY_SECONDS = 60.0
_MSGTEXT_LOCK = threading.Lock()
_MSGTEXT = {"fn": None, "file": None, "mtime": None, "fail_key": None, "retry_at": 0.0, "seq": 0}


def _msgtext_candidates() -> list[Path]:
    out = []
    env = str(os.environ.get("MSGTEXT_PY") or "").strip()
    if env:
        out.append(Path(env).expanduser())
    try:
        out.append(Path(__file__).resolve().parent / "msgtext.py")
    except Exception:
        pass
    try:
        out.append(Path.home() / ".local" / "lib" / "msgtext" / "msgtext.py")
    except Exception:
        pass
    return out


def _msgtext_load(path: Path):
    import importlib.util

    _MSGTEXT["seq"] += 1
    spec = importlib.util.spec_from_file_location(f"_msgtext_rules_{_MSGTEXT['seq']}", str(path))
    if spec is None or spec.loader is None:
        raise ImportError("cannot load msgtext.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fn = getattr(module, "fix_newlines", None)
    if not callable(fn):
        raise ImportError("msgtext.py has no fix_newlines")
    if tuple(fn("a\\nb")) != ("a\nb", 1):
        raise ImportError("msgtext.py failed its probe")
    return fn


def _msgtext_rule():
    """The loaded fix_newlines, or None (then texts are sent unchanged)."""
    with _MSGTEXT_LOCK:
        found = None
        for path in _msgtext_candidates():
            try:
                if path.is_file():
                    st = path.stat()
                    # mtime plus size: a copy that keeps the old mtime (cp -p, Copy-Item) still reloads
                    found = (path, (st.st_mtime_ns, st.st_size))
                    break
            except OSError:
                continue
        if found is None:
            if _MSGTEXT["fn"] is not None:
                LOG.warning("msgtext-newline-guard v2: msgtext.py not found; texts sent unchanged")
            _MSGTEXT.update(fn=None, file=None, mtime=None)
            return None
        path, mtime = found
        if _MSGTEXT["fn"] is not None and _MSGTEXT["file"] == str(path) and _MSGTEXT["mtime"] == mtime:
            return _MSGTEXT["fn"]
        key = f"{path}\0{mtime}"
        if _MSGTEXT["fail_key"] == key and time.monotonic() < _MSGTEXT["retry_at"]:
            return _MSGTEXT["fn"]
        try:
            fn = _msgtext_load(path)
        except Exception as exc:  # broken file: keep the previously loaded rule (or none), retry later
            _MSGTEXT.update(fail_key=key, retry_at=time.monotonic() + MSGTEXT_RETRY_SECONDS)
            LOG.warning("msgtext-newline-guard v2: cannot load %s (%s); retry in 60s", path, type(exc).__name__)
            return _MSGTEXT["fn"]
        _MSGTEXT.update(fn=fn, file=str(path), mtime=mtime, fail_key=None)
        LOG.info("msgtext-newline-guard v2: active (%s)", path)
        return fn


try:
    if os.environ.get("MSGTEXT_RAW") == "1":
        LOG.info("msgtext-newline-guard v2: MSGTEXT_RAW=1, texts sent unchanged")
    elif _msgtext_rule() is None:
        LOG.info("msgtext-newline-guard v2: msgtext.py not found; texts sent unchanged")
except Exception:  # never block start-up
    pass


def msgtext_raw_requested(body, headers) -> bool:
    """Per-request opt-out: JSON "rawText": true or header X-Msgtext-Raw: 1."""
    try:
        if isinstance(body, dict) and body.get("rawText") is True:
            return True
        return str((headers.get("X-Msgtext-Raw") if headers is not None else "") or "").strip() == "1"
    except Exception:
        return False


# Cross-check: with every literal \r\n / \n removed, the corrected text must equal
# the original character for character (the rule may only turn literal \n into
# line breaks and must not touch anything else).
_MSGTEXT_ESC = re.compile(r"\\r\\n|\\n")


def msgtext_fix(text, raw: bool = False):
    """(text, restored_count); unchanged on raw, missing rule or any error."""
    try:
        if raw or not isinstance(text, str) or "\\n" not in text:
            return text, 0
        if os.environ.get("MSGTEXT_RAW") == "1":
            return text, 0
        fn = _msgtext_rule()
        if fn is None:
            return text, 0
        fixed, count = fn(text)
        if (isinstance(count, int) and not isinstance(count, bool) and count > 0
                and isinstance(fixed, str) and canonical_text(fixed).strip()
                and len(fixed) < len(text)
                and fixed.count("\n") - text.count("\n") == count
                and _MSGTEXT_ESC.sub("", fixed.replace("\n", "")) == _MSGTEXT_ESC.sub("", text)):
            return fixed, count
    except Exception as exc:
        LOG.warning("msgtext fix failed (%s); sending text unchanged", type(exc).__name__)
    return text, 0


FILE_FETCH_MAX_BYTES = 50 * 1024 * 1024
FILE_CHAT_ID_RE = re.compile(r"[A-Za-z0-9_@.\-]{1,160}")
FILE_PUBLIC_KEYS = (
    "chatId", "localId", "fileName", "expectedSizeBytes", "searchedMonths", "candidates",
    "shard", "candidateShards",
)


def optional_shard(value) -> int | None:
    """D1 (2026-11-09): the message shard a /v1/attachments or /v1/media item
    came from.  Long chats span several message_N.db shards whose localIds
    restart, so the worker refuses an ambiguous localId (409) unless this is
    passed; listings put it into their fetch links."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text.isdigit():
        raise ValueError("shard must be a message shard number")
    shard = int(text)
    if shard > 9999:
        raise ValueError("shard must be a message shard number")
    return shard
# Explicit map so the result does not depend on the Windows registry; anything
# else (including HTML/SVG) is served as an opaque download.
FILE_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ppt": "application/vnd.ms-powerpoint",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".json": "application/json",
    ".zip": "application/zip",
    ".rar": "application/vnd.rar",
    ".7z": "application/x-7z-compressed",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".mp3": "audio/mpeg",
    ".mp4": "video/mp4",
    ".silk": "audio/silk",
    ".wxgf": "application/octet-stream",
}
MEDIA_FETCH_MAX_BYTES = 200 * 1024 * 1024
MEDIA_FETCH_DIR = RUNTIME_HOME / "state" / "media-fetch"


def file_content_type(filename: str) -> str:
    return FILE_CONTENT_TYPES.get(os.path.splitext(str(filename))[1].casefold(), "application/octet-stream")


def content_disposition(filename: str) -> str:
    """attachment; ASCII fallback plus RFC 5987 filename* for non-ASCII names."""
    fallback = "".join(
        ch if 32 <= ord(ch) < 127 and ch not in '"\\;' else "_" for ch in str(filename)
    ) or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(str(filename), safe='')}"


class FileFetchError(RuntimeError):
    def __init__(self, status: int, reason: str, message: str):
        super().__init__(message)
        self.status = status
        self.reason = reason


def read_verified_message_file(found: dict, max_bytes: int = FILE_FETCH_MAX_BYTES):
    """Re-check the bridge's answer and read the bytes inside msg/file only."""
    root = str(found.get("fileRoot") or "")
    path = str(found.get("path") or "")
    expected_md5 = str(found.get("md5") or "").lower()
    if not root or not path or not re.fullmatch(r"[0-9a-f]{32}", expected_md5):
        raise FileFetchError(503, "lookup_incomplete", "The bridge returned an incomplete file match")
    real_root = os.path.realpath(root)
    parts = [part.casefold() for part in Path(real_root).parts]
    if len(parts) < 4 or parts[-2:] != ["msg", "file"] or parts[-4] != "xwechat_files":
        raise FileFetchError(403, "outside_file_store", "Only files under xwechat_files/<account>/msg/file are served")
    real_path = os.path.realpath(path)
    norm_root, norm_path = os.path.normcase(real_root), os.path.normcase(real_path)
    try:
        inside = norm_path != norm_root and os.path.commonpath([norm_path, norm_root]) == norm_root
    except ValueError:
        inside = False
    if not inside or os.path.islink(path) or not os.path.isfile(real_path):
        raise FileFetchError(403, "outside_file_store", "Only files under xwechat_files/<account>/msg/file are served")
    if os.path.getsize(real_path) > max_bytes:
        raise FileFetchError(413, "too_large", f"The file exceeds the {max_bytes} byte limit")
    with open(real_path, "rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise FileFetchError(413, "too_large", f"The file exceeds the {max_bytes} byte limit")
    md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
    expected_size = found.get("sizeBytes")
    if md5 != expected_md5 or (expected_size is not None and len(data) != int(expected_size)):
        raise FileFetchError(409, "file_changed", "The local file changed after verification; retry")
    return data, md5, hashlib.sha256(data).hexdigest()


class BridgeWorkerError(RuntimeError):
    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.details = details or {}


def _process_session_id(pid: int) -> int | None:
    """Return the Windows session id without inspecting process credentials."""
    if os.name != "nt":
        return None
    session_id = ctypes.c_uint()
    ok = ctypes.windll.kernel32.ProcessIdToSessionId(int(pid), ctypes.byref(session_id))
    return int(session_id.value) if ok else None


# -- P1 2026-11-09: Weixin build identity -------------------------------------
def weixin_file_version(path) -> str | None:
    """FileVersion (a.b.c.d) from the PE version resource; None off Windows or on error."""
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes

        version = ctypes.WinDLL("version")
        version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        version.GetFileVersionInfoW.restype = wintypes.BOOL
        version.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                           ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)]
        version.VerQueryValueW.restype = wintypes.BOOL
        size = version.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return None
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
            return None
        pointer = ctypes.c_void_p()
        length = wintypes.UINT()
        if not version.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)):
            return None
        if length.value < 16 or not pointer.value:
            return None
        words = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32 * 4)).contents
        if words[0] != 0xFEEF04BD:  # VS_FIXEDFILEINFO signature
            return None
        ms, ls = int(words[2]), int(words[3])
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except Exception:
        return None


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_json_file(path: Path) -> dict | None:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_json_atomic(path: Path, value: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


class Win32Windows:
    """Top-level window enumeration and ShowWindowAsync through user32 only.

    No keyboard, no SendInput, no focus change: ShowWindowAsync posts the show
    request to the owning thread, so a hung Weixin cannot block the gateway.
    """

    def top_level(self) -> list[dict]:
        if os.name != "nt":
            return []
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetWindow.restype = wintypes.HWND
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsIconic.argtypes = [wintypes.HWND]
        rows: list[dict] = []
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def collect(hwnd, _):
            try:
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                title = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, title, 256)
                klass = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(hwnd, klass, 256)
                rect = wintypes.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
                rows.append({
                    "hwnd": int(hwnd or 0),
                    "pid": int(pid.value),
                    "title": title.value,
                    "className": klass.value,
                    "visible": bool(user32.IsWindowVisible(hwnd)),
                    "iconic": bool(user32.IsIconic(hwnd)),
                    "owner": int(user32.GetWindow(hwnd, 4) or 0),  # GW_OWNER
                    "rect": [rect.left, rect.top, rect.right, rect.bottom],
                })
            except Exception:
                pass
            return True

        user32.EnumWindows(callback_type(collect), 0)
        return rows

    def show_async(self, hwnd: int, command: int) -> bool:
        if os.name != "nt":
            return False
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindowAsync.restype = wintypes.BOOL
        return bool(user32.ShowWindowAsync(wintypes.HWND(int(hwnd)), int(command)))


def mask_identifier(value: str | None) -> str | None:
    if not value:
        return None
    if len(value) <= 7:
        return value[:1] + "***"
    return value[:3] + "***" + value[-3:]


def sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def safe_identifier(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value or ""):
        raise ValueError("Unsupported database identifier")
    return '"' + value + '"'


def bounded_int(value: str | int | None, default: int, low: int, high: int) -> int:
    try:
        result = int(value) if value not in (None, "") else default
    except (TypeError, ValueError) as exc:
        raise ValueError("Expected an integer") from exc
    if result < low or result > high:
        raise ValueError(f"Integer must be between {low} and {high}")
    return result


def clamped_int(value, default: int, low: int, high: int) -> int:
    """Like bounded_int, but clamps instead of raising (optional config knobs)."""
    try:
        result = int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        result = default
    return max(low, min(high, result))


def json_safe(value):
    if isinstance(value, bytes):
        return {"bytes": len(value), "sha256": hashlib.sha256(value).hexdigest()}
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


class Archive:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def _db(self):
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self):
        with self._lock, self._db() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                  id TEXT PRIMARY KEY,
                  ts INTEGER NOT NULL,
                  type INTEGER NOT NULL,
                  from_self INTEGER NOT NULL,
                  is_group INTEGER NOT NULL,
                  sender TEXT,
                  room_id TEXT,
                  content TEXT,
                  sign TEXT,
                  xml TEXT,
                  thumb TEXT,
                  extra TEXT,
                  observed_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(ts DESC);
                CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(room_id, sender, ts DESC);
                CREATE TABLE IF NOT EXISTS outbound_requests (
                  idempotency_key TEXT PRIMARY KEY,
                  receiver TEXT NOT NULL,
                  body_sha256 TEXT NOT NULL,
                  status TEXT NOT NULL,
                  result_code INTEGER,
                  created_at TEXT NOT NULL,
                  completed_at TEXT,
                  updated_at TEXT,
                  detail_json TEXT,
                  attempt_count INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS group_requests (
                  idempotency_key TEXT PRIMARY KEY,
                  body_sha256 TEXT NOT NULL,
                  status TEXT NOT NULL,
                  result_code INTEGER,
                  created_at TEXT NOT NULL,
                  completed_at TEXT,
                  updated_at TEXT,
                  detail_json TEXT,
                  attempt_count INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS agentx_ops (
                  idempotency_key TEXT PRIMARY KEY,
                  operation TEXT NOT NULL,
                  target TEXT NOT NULL,
                  body_sha256 TEXT NOT NULL,
                  status TEXT NOT NULL,
                  result_code INTEGER,
                  created_at TEXT NOT NULL,
                  completed_at TEXT,
                  updated_at TEXT,
                  detail_json TEXT,
                  attempt_count INTEGER NOT NULL DEFAULT 1
                );
                """
            )
            columns = {
                row["name"] for row in db.execute("PRAGMA table_info(outbound_requests)")
            }
            if "updated_at" not in columns:
                db.execute("ALTER TABLE outbound_requests ADD COLUMN updated_at TEXT")
            if "detail_json" not in columns:
                db.execute("ALTER TABLE outbound_requests ADD COLUMN detail_json TEXT")
            if "attempt_count" not in columns:
                db.execute(
                    "ALTER TABLE outbound_requests ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 1"
                )
            now = utc_now()
            cutoff = (
                datetime.now(timezone.utc) - timedelta(seconds=OUTBOUND_PENDING_STALE_SECONDS)
            ).isoformat()
            db.execute(
                "UPDATE outbound_requests SET status='verified', updated_at=COALESCE(updated_at,completed_at,created_at) "
                "WHERE status='sent'"
            )
            db.execute(
                "UPDATE outbound_requests SET status='indeterminate', updated_at=COALESCE(updated_at,completed_at,created_at) "
                "WHERE status='failed'"
            )
            db.execute(
                "UPDATE outbound_requests SET updated_at=COALESCE(updated_at,created_at,?) "
                "WHERE updated_at IS NULL",
                (now,),
            )
            db.execute(
                "UPDATE outbound_requests SET status='indeterminate', "
                "completed_at=COALESCE(completed_at, ?), updated_at=? "
                "WHERE status='pending' AND COALESCE(updated_at,created_at) < ?",
                (now, now, cutoff),
            )

    def save_message(self, message):
        record = {
            "id": str(message.id),
            "ts": int(message.ts),
            "type": int(message.type),
            "from_self": 1 if message.from_self() else 0,
            "is_group": 1 if message.from_group() else 0,
            "sender": message.sender,
            "room_id": message.roomid,
            "content": message.content,
            "sign": message.sign,
            "xml": message.xml,
            "thumb": message.thumb,
            "extra": message.extra,
            "observed_at": utc_now(),
        }
        with self._lock, self._db() as db:
            db.execute(
                """
                INSERT INTO messages(id, ts, type, from_self, is_group, sender, room_id,
                                     content, sign, xml, thumb, extra, observed_at)
                VALUES(:id, :ts, :type, :from_self, :is_group, :sender, :room_id,
                       :content, :sign, :xml, :thumb, :extra, :observed_at)
                ON CONFLICT(id) DO UPDATE SET
                  content=excluded.content, xml=excluded.xml, thumb=excluded.thumb,
                  extra=excluded.extra, observed_at=excluded.observed_at
                """,
                record,
            )

    def recent(self, limit: int, chat_id: str | None = None, query: str | None = None):
        clauses = []
        params: list = []
        if chat_id:
            clauses.append("(room_id = ? OR (room_id = '' AND sender = ?))")
            params.extend([chat_id, chat_id])
        if query:
            clauses.append("content LIKE ? ESCAPE '\\'")
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.append(f"%{escaped}%")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock, self._db() as db:
            rows = db.execute(
                f"SELECT * FROM messages{where} ORDER BY ts DESC LIMIT ?", [*params, limit]
            ).fetchall()
        return [dict(row) for row in rows]

    def counts(self):
        with self._lock, self._db() as db:
            row = db.execute(
                "SELECT COUNT(*) AS messages, COUNT(DISTINCT CASE WHEN room_id != '' THEN room_id ELSE sender END) AS chats, MIN(ts) AS earliest, MAX(ts) AS latest FROM messages"
            ).fetchone()
            outbox = db.execute("SELECT COUNT(*) AS n FROM outbound_requests").fetchone()["n"]
            groups = db.execute("SELECT COUNT(*) AS n FROM group_requests").fetchone()["n"]
            agentx = db.execute("SELECT COUNT(*) AS n FROM agentx_ops").fetchone()["n"]
        return {**dict(row), "outboundRequests": outbox, "groupRequests": groups,
                "agentxOps": agentx}

    def begin_send(self, key: str, receiver: str, text: str):
        return self.begin_send_digest(key, receiver, text_sha256(text))

    def begin_send_digest(self, key: str, receiver: str, digest: str):
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM outbound_requests WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if existing:
                if existing["receiver"] != receiver or existing["body_sha256"] != digest:
                    raise ValueError("Idempotency key was already used for a different send")
                if existing["status"] == "failed_retryable":
                    now = utc_now()
                    claimed = db.execute(
                        "UPDATE outbound_requests SET status='pending', result_code=NULL, "
                        "completed_at=NULL, updated_at=?, detail_json=NULL, "
                        "attempt_count=attempt_count+1 "
                        "WHERE idempotency_key=? AND status='failed_retryable'",
                        (now, key),
                    )
                    record = dict(db.execute(
                        "SELECT * FROM outbound_requests WHERE idempotency_key=?", (key,)
                    ).fetchone())
                    return record, claimed.rowcount == 1
                return dict(existing), False
            db.execute(
                "INSERT INTO outbound_requests"
                "(idempotency_key,receiver,body_sha256,status,result_code,created_at,completed_at,updated_at,detail_json,attempt_count) "
                "VALUES(?, ?, ?, 'pending', NULL, ?, NULL, ?, NULL, 1)",
                (key, receiver, digest, utc_now(), utc_now()),
            )
            record = dict(db.execute(
                "SELECT * FROM outbound_requests WHERE idempotency_key=?", (key,)
            ).fetchone())
        return record, True

    def expire_stale_pending(self):
        """Close abandoned async claims without touching active, recent sends."""
        now = utc_now()
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=OUTBOUND_PENDING_STALE_SECONDS)
        ).isoformat()
        detail = json.dumps(
            {
                "error": "Pending send exceeded the recovery window after a gateway interruption",
                "stage": "stale_pending_recovery",
                "dispatchAttempted": None,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        with self._lock, self._db() as db:
            changed = db.execute(
                "UPDATE outbound_requests SET status='indeterminate', result_code=2, "
                "completed_at=COALESCE(completed_at, ?), updated_at=?, detail_json=? "
                "WHERE status='pending' AND COALESCE(updated_at,created_at) < ?",
                (now, now, detail, cutoff),
            )
            group_detail = json.dumps(
                {
                    "error": "Pending group creation exceeded the recovery window after a gateway interruption",
                    "stage": "stale_pending_recovery",
                    "dispatchAttempted": None,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            changed_groups = db.execute(
                "UPDATE group_requests SET status='indeterminate', result_code=2, "
                "completed_at=COALESCE(completed_at, ?), updated_at=?, detail_json=? "
                "WHERE status='pending' AND COALESCE(updated_at,created_at) < ?",
                (now, now, group_detail, cutoff),
            )
            agentx_detail = json.dumps(
                {
                    "error": "Pending pin/remark exceeded the recovery window after a gateway interruption",
                    "stage": "stale_pending_recovery",
                    "verified": False,
                    "dispatchAttempted": None,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            changed_agentx = db.execute(
                "UPDATE agentx_ops SET status='indeterminate', result_code=2, "
                "completed_at=COALESCE(completed_at, ?), updated_at=?, detail_json=? "
                "WHERE status='pending' AND COALESCE(updated_at,created_at) < ?",
                (now, now, agentx_detail, cutoff),
            )
            changed_count = changed.rowcount + changed_groups.rowcount + changed_agentx.rowcount
        return changed_count

    def update_send(self, key: str, status: str, result_code: int | None, detail: dict | None = None):
        if status not in {"pending", "verified", "failed_retryable", "indeterminate"}:
            raise ValueError("Unsupported outbound status")
        now = utc_now()
        with self._lock, self._db() as db:
            changed = db.execute(
                "UPDATE outbound_requests SET status=?, result_code=?, completed_at=?, "
                "updated_at=?, detail_json=? WHERE idempotency_key=? AND status='pending'",
                (
                    status,
                    result_code,
                    None if status == "pending" else now,
                    now,
                    json.dumps(json_safe(detail or {}), ensure_ascii=False, separators=(",", ":")),
                    key,
                ),
            )
            if changed.rowcount != 1:
                current = db.execute(
                    "SELECT status FROM outbound_requests WHERE idempotency_key=?", (key,)
                ).fetchone()
                if current is None:
                    raise KeyError("Unknown idempotency key")
                if current["status"] != status:
                    raise RuntimeError(
                        f"Outbound transition lost: pending -> {status}; current={current['status']}"
                    )
        return self.get_send(key)

    def get_send(self, key: str):
        self.expire_stale_pending()
        with self._lock, self._db() as db:
            row = db.execute(
                "SELECT * FROM outbound_requests WHERE idempotency_key=?", (key,)
            ).fetchone()
        if row is None:
            raise KeyError("Unknown idempotency key")
        result = dict(row)
        raw = result.pop("detail_json", None)
        if raw:
            try:
                result["detail"] = json.loads(raw)
            except ValueError:
                result["detail"] = {"raw": raw}
        return result

    def begin_group(self, key: str, members: list[dict]):
        digest = hashlib.sha256(
            json.dumps(members, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM group_requests WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if existing:
                if existing["body_sha256"] != digest:
                    raise ValueError("Idempotency key was already used for a different group")
                if existing["status"] == "failed_retryable":
                    now = utc_now()
                    claimed = db.execute(
                        "UPDATE group_requests SET status='pending', result_code=NULL, "
                        "completed_at=NULL, updated_at=?, detail_json=NULL, "
                        "attempt_count=attempt_count+1 WHERE idempotency_key=? AND status='failed_retryable'",
                        (now, key),
                    )
                    record = dict(db.execute(
                        "SELECT * FROM group_requests WHERE idempotency_key=?", (key,)
                    ).fetchone())
                    return record, claimed.rowcount == 1
                return dict(existing), False
            now = utc_now()
            db.execute(
                "INSERT INTO group_requests"
                "(idempotency_key,body_sha256,status,result_code,created_at,completed_at,updated_at,detail_json,attempt_count) "
                "VALUES(?, ?, 'pending', NULL, ?, NULL, ?, NULL, 1)",
                (key, digest, now, now),
            )
            record = dict(db.execute(
                "SELECT * FROM group_requests WHERE idempotency_key=?", (key,)
            ).fetchone())
        return record, True

    def update_group(self, key: str, status: str, result_code: int | None, detail: dict | None = None):
        if status not in {"pending", "verified", "failed_retryable", "indeterminate"}:
            raise ValueError("Unsupported group status")
        now = utc_now()
        with self._lock, self._db() as db:
            changed = db.execute(
                "UPDATE group_requests SET status=?, result_code=?, completed_at=?, "
                "updated_at=?, detail_json=? WHERE idempotency_key=? AND status='pending'",
                (
                    status,
                    result_code,
                    None if status == "pending" else now,
                    now,
                    json.dumps(json_safe(detail or {}), ensure_ascii=False, separators=(",", ":")),
                    key,
                ),
            )
            if changed.rowcount != 1:
                current = db.execute(
                    "SELECT status FROM group_requests WHERE idempotency_key=?", (key,)
                ).fetchone()
                if current is None:
                    raise KeyError("Unknown group idempotency key")
                if current["status"] != status:
                    raise RuntimeError(
                        f"Group transition lost: pending -> {status}; current={current['status']}"
                    )
        return self.get_group(key)

    def get_group(self, key: str):
        self.expire_stale_pending()
        with self._lock, self._db() as db:
            row = db.execute(
                "SELECT * FROM group_requests WHERE idempotency_key=?", (key,)
            ).fetchone()
        if row is None:
            raise KeyError("Unknown group idempotency key")
        result = dict(row)
        raw = result.pop("detail_json", None)
        if raw:
            try:
                result["detail"] = json.loads(raw)
            except ValueError:
                result["detail"] = {"raw": raw}
        return result

    # -- wechat-agent pin/remark ledger (2026-10-27) -------------------------
    def begin_agentx(self, key: str, operation: str, target: str, body: dict):
        """Claim an idempotency key for one pin/remark request.

        Same key + same body returns the stored record (``should_run`` False),
        except a ``failed_retryable`` record, which is re-claimed.  Same key +
        different operation/body raises AgentxKeyConflict (HTTP 409).
        """
        digest = hashlib.sha256(
            json.dumps({"operation": operation, "body": body}, ensure_ascii=False,
                       sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM agentx_ops WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if existing:
                if existing["operation"] != operation or existing["body_sha256"] != digest:
                    raise AgentxKeyConflict(
                        "Idempotency key was already used for a different pin/remark request"
                    )
                if existing["status"] == "failed_retryable":
                    now = utc_now()
                    claimed = db.execute(
                        "UPDATE agentx_ops SET status='pending', result_code=NULL, "
                        "completed_at=NULL, updated_at=?, detail_json=NULL, "
                        "attempt_count=attempt_count+1 "
                        "WHERE idempotency_key=? AND status='failed_retryable'",
                        (now, key),
                    )
                    record = dict(db.execute(
                        "SELECT * FROM agentx_ops WHERE idempotency_key=?", (key,)
                    ).fetchone())
                    return record, claimed.rowcount == 1
                return dict(existing), False
            now = utc_now()
            db.execute(
                "INSERT INTO agentx_ops"
                "(idempotency_key,operation,target,body_sha256,status,result_code,created_at,"
                "completed_at,updated_at,detail_json,attempt_count) "
                "VALUES(?, ?, ?, ?, 'pending', NULL, ?, NULL, ?, NULL, 1)",
                (key, operation, target, digest, now, now),
            )
            record = dict(db.execute(
                "SELECT * FROM agentx_ops WHERE idempotency_key=?", (key,)
            ).fetchone())
        return record, True

    def update_agentx(self, key: str, status: str, result_code: int | None, detail: dict | None = None):
        if status not in {"verified", "failed_retryable", "indeterminate", "conflict", "rejected"}:
            raise ValueError("Unsupported pin/remark status")
        now = utc_now()
        with self._lock, self._db() as db:
            changed = db.execute(
                "UPDATE agentx_ops SET status=?, result_code=?, completed_at=?, "
                "updated_at=?, detail_json=? WHERE idempotency_key=? AND status='pending'",
                (
                    status,
                    result_code,
                    now,
                    now,
                    json.dumps(json_safe(detail or {}), ensure_ascii=False, separators=(",", ":")),
                    key,
                ),
            )
            if changed.rowcount != 1:
                current = db.execute(
                    "SELECT status FROM agentx_ops WHERE idempotency_key=?", (key,)
                ).fetchone()
                if current is None:
                    raise KeyError("Unknown pin/remark idempotency key")
                if current["status"] != status:
                    raise RuntimeError(
                        f"pin/remark transition lost: pending -> {status}; current={current['status']}"
                    )
        return self.get_agentx(key)

    def peek_agentx_conflict(self, key: str, operation: str, body: dict) -> bool:
        """True when ``key`` already names a different agentx request (409, no gate)."""
        digest = hashlib.sha256(
            json.dumps({"operation": operation, "body": body}, ensure_ascii=False,
                       sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        with self._lock, self._db() as db:
            row = db.execute(
                "SELECT operation, body_sha256 FROM agentx_ops WHERE idempotency_key=?", (key,)
            ).fetchone()
        return bool(row) and (row["operation"] != operation or row["body_sha256"] != digest)

    def peek_send_conflict(self, key: str, receiver: str, text: str) -> bool:
        return self.peek_send_digest_conflict(key, receiver, text_sha256(text))

    def peek_send_digest_conflict(self, key: str, receiver: str, digest: str) -> bool:
        with self._lock, self._db() as db:
            row = db.execute(
                "SELECT receiver, body_sha256 FROM outbound_requests WHERE idempotency_key=?", (key,)
            ).fetchone()
        return bool(row) and (row["receiver"] != receiver or row["body_sha256"] != digest)

    def filehelper_sent_hashes(self) -> set:
        """body_sha256 of every text the gateway sent to filehelper (GW15 exclusion)."""
        with self._lock, self._db() as db:
            rows = db.execute(
                "SELECT DISTINCT body_sha256 FROM outbound_requests WHERE receiver='filehelper'"
            ).fetchall()
        return {str(row[0]).casefold() for row in rows if row[0]}

    def get_agentx(self, key: str):
        self.expire_stale_pending()
        with self._lock, self._db() as db:
            row = db.execute(
                "SELECT * FROM agentx_ops WHERE idempotency_key=?", (key,)
            ).fetchone()
        if row is None:
            raise KeyError("Unknown pin/remark idempotency key")
        result = dict(row)
        raw = result.pop("detail_json", None)
        if raw:
            try:
                result["detail"] = json.loads(raw)
            except ValueError:
                result["detail"] = {"raw": raw}
        return result


class AgentxKeyConflict(Exception):
    """Idempotency key reused with a different pin/remark body (HTTP 409)."""


AGENTX_ID_RE = re.compile(r"[A-Za-z0-9_@.\-]{1,160}")
# wechat-agent native UI writes.  Wave 1 (2026-10-27): pin, remark.  Wave 2
# (2026-10-28): labels (GW17), phone (GW21), label create (GW20), mute (GW24,
# explicit user command only) and group text with @ (GW23).
AGENTX_WRITE_PATHS = {
    "/v1/sessions/pin": "pin",
    "/v1/contacts/remark": "remark",
    "/v1/contacts/labels": "labels",
    "/v1/contacts/phone": "phone",
    "/v1/labels": "labelCreate",
    "/v1/sessions/mute": "mute",
    "/v1/messages/text-at": "sendAt",
}
WRITE_PATH_ALIASES = {"/v1/contacts/phones": "/v1/contacts/phone"}
# Every POST that changes Weixin goes through the agentx_admin gate (GW2 pause
# -> 423, GW9/GW11 quota and rate limits -> 429) and its ops ledger.
# 2026-12-03: friend requests from a chat card and group invites (agentx_social).
# They have their own plan/preflight/execute modes, ledger and limits; execute
# additionally needs the owner's hand-typed filehelper command (USER_COMMAND).
SOCIAL_PATHS = {"/v1/contacts/friend-requests": "friendAdd", "/v1/groups/invite": "groupInvite"}
GATED_WRITE_PATHS = (frozenset(AGENTX_WRITE_PATHS) | {"/v1/messages/text", "/v1/messages/file", "/v1/messages/image", "/v1/groups"}
                     | frozenset(SOCIAL_PATHS))
USER_COMMAND_CONFIRMATION = "USER_COMMAND"
USER_COMMAND_PATHS = frozenset({"/v1/sessions/mute", "/v1/messages/text-at"})
AGENTX_WORKER_OPERATIONS = {
    "pin": "agentx_pin", "remark": "agentx_remark", "labels": "agentx_labels",
    "phone": "agentx_phone", "labelCreate": "agentx_create_label",
    "mute": "agentx_mute", "sendAt": "agentx_send_at",
}
AGENTX_WORKER_TIMEOUTS = {"labels": 180, "sendAt": 180}
# admin gate (kind, target field) per agentx operation; a group @-send is a send.
AGENTX_GATE = {
    "pin": ("pin", "chatId"), "remark": ("remark", "username"),
    "labels": ("labels", "username"), "phone": ("phone", "username"),
    "labelCreate": ("labelCreate", None), "mute": ("mute", "chatId"),
    "sendAt": ("send", "groupId"),
}
# The user's 12 labels (DESIGN D20) are never managed, whatever a file says.
AGENTX_FROZEN_LABEL_IDS = frozenset(range(1, 13))
MANAGED_LABELS_PATH = RUNTIME_HOME / "state" / "agentx-managed-labels.json"
PHONE_RE = re.compile(r"[0-9]{3,32}")
AGENTX_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{16,200}")
# GW6 (fix 2026-10-28): history cursors may be composite s:<sort_seq>:<shard>:<local_id>
HISTORY_CURSOR_RE = re.compile(r"(?:s:)?\d{1,20}(?::\d{1,4}:\d{1,20})?")
CONTACT_ORIGIN_PATH_RE = re.compile(r"/v1/contacts/([A-Za-z0-9_@.\-]{1,160})/origin")
APP_DIR = Path(__file__).resolve().parent
AGENTX_UI_TIMEOUT = 150
AGENTX_TEXT_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")
AGENTX_MULTILINE_FORBIDDEN = re.compile(r"[\x00-\x09\x0b-\x1f\x7f\u2028\u2029]")
AGENTX_REJECT_STAGES = {"validation", "target_lookup"}
AGENTX_HTTP_STATUS = {
    "verified": 200, "indeterminate": 200, "pending": 202,
    "conflict": 409, "rejected": 422, "failed_retryable": 503,
}


def query_flag(value, default: bool) -> bool:
    if value is None or value == "":
        return default
    text = str(value).strip().casefold()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Expected 0/1 flag, got {value!r}")


def bounded_float(value, default: float, low: float, high: float) -> float:
    try:
        result = float(value) if value not in (None, "") else default
    except (TypeError, ValueError) as exc:
        raise ValueError("Expected a number") from exc
    if not (low <= result <= high):
        raise ValueError(f"Number must be between {low} and {high}")
    return result


def agentx_exact_id(value, field: str, *, required: bool = True) -> str | None:
    text = str(value or "").strip()
    if not text:
        if required:
            raise ValueError(f"{field} is required")
        return None
    if not AGENTX_ID_RE.fullmatch(text) or ".." in text:
        raise ValueError(f"{field} must be one exact wxid or chatroom id")
    return text


def agentx_module(name: str):
    """Import a sibling agentx_* module (stdlib only) into the resident gateway."""
    import importlib

    here = str(APP_DIR)
    if here not in sys.path:
        sys.path.insert(0, here)
    return importlib.import_module(name)


def worker_error_status(exc) -> int:
    """HTTP status for a BridgeWorkerError raised by a wave-2 read operation."""
    text = str(exc)
    if text.startswith(("ValueError", "TypeError")):
        return 400
    if text.startswith(("LookupError", "KeyError", "FileNotFoundError")):
        return 404
    return 503


# Messages Python itself puts on ValueError for conversion/unpacking faults.
# On wave-1 reads these come from drifted DB rows, not from the caller.
_BUILTIN_VALUE_ERROR_HINTS = (
    "invalid literal for", "could not convert", "not enough values to unpack",
    "too many values to unpack", "unconverted data remains", "does not match format",
    "embedded null", "主密钥",
)


def wave1_worker_bad_request(exc) -> bool:
    """Review fix 2026-11-09: 400 only for worker input-validation ValueErrors."""
    text = str(exc)
    if not text.startswith("ValueError"):
        return False
    stage = (getattr(exc, "details", None) or {}).get("stage")
    if stage not in (None, "validation"):
        return False
    lowered = text.lower()
    return not any(hint.lower() in lowered for hint in _BUILTIN_VALUE_ERROR_HINTS)


class ManagedLabels:
    """Label ids the assistant created (POST /v1/labels) or the owner listed.

    D21: label writes may only add/remove these ids; the 12 original labels
    are excluded even if a file or the config names them.
    """

    def __init__(self, path: Path, config: dict | None = None):
        self.path = Path(path)
        self._lock = threading.Lock()
        configured = ((config or {}).get("agentxLabels") or {}).get("managedIds") or []
        self.config_ids = {int(i) for i in configured if str(i).isdigit()}

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            LOG.warning("managed label registry unreadable: %s", self.path)
            return {}
        labels = data.get("labels") if isinstance(data, dict) else None
        if not isinstance(labels, dict):
            return {}
        return {int(k): v for k, v in labels.items() if str(k).isdigit()}

    def ids(self) -> list[int]:
        return sorted((set(self.load()) | self.config_ids) - AGENTX_FROZEN_LABEL_IDS)

    def view(self) -> dict:
        labels = self.load()
        return {"ids": self.ids(), "labels": {str(k): v for k, v in sorted(labels.items())},
                "configIds": sorted(self.config_ids), "frozenIds": sorted(AGENTX_FROZEN_LABEL_IDS)}

    def add(self, label_id, name: str, source: str) -> None:
        label_id = int(label_id)
        if label_id in AGENTX_FROZEN_LABEL_IDS:
            return
        with self._lock:
            labels = self.load()
            labels[label_id] = {"name": name, "source": source, "addedAt": utc_now()}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps({"labels": {str(k): v for k, v in sorted(labels.items())}},
                                      ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)


# Fix 2026-10-28 (GW1/GW3/GW9/GW10/GW14): one bridge process at a time is
# still the rule (the decrypted-profile cache and the Weixin UI are shared),
# but waiters are served by priority instead of first-come, and each class
# waits as long as its job needs.  Lower number = served first.
WORKER_PRIORITY = {"send": 0, "ui": 1, "probe": 2, "hook": 3, "read": 4, "bulk": 5}
# Seconds a caller of each class waits for the bridge before 503 gateway_lock.
# Bridge ops that read no decrypted profile and click nothing (bridge_worker
# skips its file lock for them too).
LOCK_FREE_WORKER_OPERATIONS = frozenset({"probe"})
# (sends: >= 60 s per GW9; lock wait + worker timeout stays under the Mac
# write proxy's 200 s budget for slow paths)
WORKER_LOCK_WAIT = {"send": 60.0, "ui": 45.0, "probe": 30.0, "hook": 25.0, "read": 45.0, "bulk": 15.0}


class PriorityWorkerLock:
    """Mutex whose waiters are granted in (priority, arrival) order.

    Drop-in for the ``threading.Lock`` the gateway used (``acquire``,
    ``release``, ``locked``) so hooks and tests that only call ``locked()``
    keep working.  A plain ``acquire()`` counts as priority "read".
    """

    def __init__(self):
        self._cond = threading.Condition(threading.Lock())
        self._held = False
        self._holder: str | None = None
        self._waiters: list[tuple[int, int]] = []
        self._ticket = 0
        self.granted: dict[str, int] = {}

    def acquire(self, blocking: bool = True, timeout: float = -1, *, priority: str = "read") -> bool:
        import heapq

        rank = WORKER_PRIORITY.get(priority, WORKER_PRIORITY["read"])
        with self._cond:
            if not self._held and not self._waiters:
                self._held, self._holder = True, priority
                self.granted[priority] = self.granted.get(priority, 0) + 1
                return True
            if not blocking:
                return False
            self._ticket += 1
            entry = (rank, self._ticket)
            heapq.heappush(self._waiters, entry)
            deadline = None if timeout is None or timeout < 0 else time.monotonic() + timeout
            try:
                while self._held or self._waiters[0] != entry:
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        return False
                    self._cond.wait(remaining if remaining is not None else 1.0)
                heapq.heappop(self._waiters)
                self._held, self._holder = True, priority
                self.granted[priority] = self.granted.get(priority, 0) + 1
                return True
            finally:
                if entry in self._waiters:
                    self._waiters.remove(entry)
                    heapq.heapify(self._waiters)
                    self._cond.notify_all()

    def release(self) -> None:
        with self._cond:
            if not self._held:
                raise RuntimeError("release of an unlocked PriorityWorkerLock")
            self._held, self._holder = False, None
            self._cond.notify_all()

    def locked(self) -> bool:
        return self._held

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False

    def snapshot(self) -> dict:
        with self._cond:
            names = {v: k for k, v in WORKER_PRIORITY.items()}
            waiting: dict[str, int] = {}
            for rank, _ in self._waiters:
                name = names.get(rank, str(rank))
                waiting[name] = waiting.get(name, 0) + 1
            return {"held": self._held, "holder": self._holder, "waiting": waiting,
                    "granted": dict(self.granted)}


class GatewayState:
    def __init__(self, config: dict):
        self.config = config
        self.archive = Archive(ARCHIVE_PATH)
        self.started_at = utc_now()
        self.phase = "starting"
        self.last_error: str | None = None
        self.stop_event = threading.Event()
        self.command_lock = threading.RLock()
        self.worker_lock = PriorityWorkerLock()
        self._priority_local = threading.local()
        # GW1: the login probe is expected (and its age enforced) once the
        # monitor runs; unit tests that never start it are not "stale".
        self.probe_expected = False
        self.probe_lock = threading.Lock()
        self.last_probe_at: float | None = None
        self.last_probe_ok: bool | None = None
        self.last_probe_error: str | None = None
        self.last_probe_ms: int | None = None
        self._probe_downgrades = 0
        self.send_lock = threading.Lock()
        self.group_lock = threading.Lock()
        # Writes are on unless config.json says false (1.1.0).  Only a JSON
        # boolean is accepted, so a quoted "false" can never be misread.
        self.allow_legacy_ui_writes = config.get("allowLegacyUiWrites", True) is True
        self.send_in_progress = threading.Event()
        self.group_in_progress = threading.Event()
        self.agentx_lock = threading.Lock()
        self.agentx_in_progress = threading.Event()
        self.last_worker_timing: dict[str, object] = {}
        self.account: str | None = None
        self.database_count = 0
        self.keep_weixin_running = bool(config.get("keepWeixinRunning", True))
        self.weixin_executable = Path(config.get("weixinExecutable", DEFAULT_WEIXIN_EXE)).resolve()
        self.monitor_interval = bounded_int(
            config.get("monitorIntervalSeconds"), 15, 10, 300
        )
        self._keepalive_failures = 0
        self._keepalive_next_launch = 0.0
        self._keepalive_state: dict[str, object] = {
            "enabled": self.keep_weixin_running,
            "action": "not-checked",
            "processCount": 0,
            "launchFailures": 0,
            "checkedAt": None,
        }
        # P1 2026-11-09: build identity, detection backend, window self-heal.
        self._weixin_dll_by_pid: dict[int, str] = {}
        self._weixin_main_pid: int | None = None
        self._build_lock = threading.Lock()
        self.weixin_build: dict | None = read_json_file(WEIXIN_BUILD_PATH)
        # Review fix: what is on disk, kept apart from the in-memory record so
        # a failed write is retried on the next tick instead of being lost.
        self._weixin_build_persisted: dict | None = dict(self.weixin_build) if self.weixin_build else None
        self._weixin_build_written_monotonic: float | None = None
        self._weixin_build_live = False
        self._weixin_build_error: str | None = None
        self.native_session: dict = {}
        self._ocr_fallback_streak = 0
        self._selftest_cache: tuple[float, dict | None] | None = None
        self.windows = Win32Windows()
        self._ui_unavailable_since: float | None = None
        self._ui_unavailable_since_iso: str | None = None
        self._self_heal_last_monotonic: float | None = None
        self._self_heal_state: dict[str, object] = {
            "enabled": config.get("windowSelfHeal", True) not in (False, 0, "0", "false", "off"),
            "afterSeconds": clamped_int(config.get("windowSelfHealAfterSeconds"), 300, 60, 3600),
            "intervalSeconds": clamped_int(config.get("windowSelfHealIntervalSeconds"),
                                           SELF_HEAL_MIN_INTERVAL_SECONDS, SELF_HEAL_MIN_INTERVAL_SECONDS, 86400),
            "showCommand": str(config.get("windowSelfHealShowCommand") or "showminnoactive")
            if str(config.get("windowSelfHealShowCommand") or "showminnoactive") in SELF_HEAL_SHOW_COMMANDS
            else "showminnoactive",
            "method": "user32.ShowWindowAsync on the unique hidden Weixin main hwnd (no keyboard, no focus)",
            "attempts": 0,
            "lastAttempt": None,
            "lastOutcome": None,
        }
        self._init_agentx_hooks(config)

    # -- wechat-agent wave 2 (2026-10-28): resident hooks -------------------
    def _bridge_busy(self) -> bool:
        return (self.send_in_progress.is_set() or self.group_in_progress.is_set()
                or self.agentx_in_progress.is_set())

    def _hook_worker(self, operation: str, payload: dict | None = None, timeout: int = 90,
                     priority: str = "bulk"):
        """Worker call for background hooks: no per-call INFO line, own timing slot."""
        return self._run_worker(operation, payload, timeout, quiet=True, priority=priority)

    def _hook_runner(self, priority: str):
        def run(operation: str, payload: dict | None = None, timeout: int = 90):
            return self._run_worker(operation, payload, timeout, quiet=True, priority=priority)
        return run

    def _init_agentx_hooks(self, config: dict):
        self.managed_labels = ManagedLabels(MANAGED_LABELS_PATH, config)
        self.hook_errors: dict[str, str] = {}
        self.last_hook_timing: dict[str, object] = {}
        self.admin = None
        self.events = None
        self.social = None
        self.contacts_watcher = None
        self.search_indexer = None
        try:
            # background probes/readbacks use the quiet worker (no per-call INFO line)
            self.admin = agentx_module("agentx_admin").AdminService(
                self, home=RUNTIME_HOME, config=config, worker=self._hook_runner("probe"))
            for kind in ("pin", "remark", "labels", "phone", "labelCreate"):
                self.admin.register_executor(
                    kind, (lambda op: lambda payload, key: self.agentx_write(op, payload, key, direct=False))(kind))
        except Exception as exc:  # fail closed: every write path answers 503
            self.hook_errors["admin"] = f"{type(exc).__name__}: {exc}"[:300]
            LOG.exception("agentx_admin unavailable; all write paths are refused")
        if self.admin is not None:
            try:
                self.social = agentx_module("agentx_social").SocialService(
                    RUNTIME_HOME, run_worker=self._social_worker, admin=self.admin,
                    connected=lambda: self.phase == "connected" and bool(self.allow_legacy_ui_writes))
            except Exception as exc:  # fail closed: the two social paths answer 503
                self.hook_errors["social"] = f"{type(exc).__name__}: {exc}"[:300]
                LOG.exception("agentx_social unavailable; friend requests and group invites are refused")
        try:
            self.events = agentx_module("agentx_events").EventFeed(
                run_worker=self._hook_runner("hook"), config=config, home=RUNTIME_HOME, log=LOG,
                busy=self._bridge_busy, ready=self._profile_feed_ready)
        except Exception as exc:
            self.hook_errors["events"] = f"{type(exc).__name__}: {exc}"[:300]
            LOG.exception("agentx_events unavailable")
        try:
            self.contacts_watcher = agentx_module("agentx_contacts").ContactsWatcher(
                run_worker=self._hook_runner("hook"), config=config,
                is_busy=lambda: self._bridge_busy() or self.worker_lock.locked(),
                is_ready=lambda: self.phase in ("connected", "profile_cached"), log=LOG)
        except Exception as exc:
            self.hook_errors["contacts"] = f"{type(exc).__name__}: {exc}"[:300]
            LOG.exception("agentx_contacts unavailable")
        try:
            self.search_indexer = agentx_module("agentx_search").SearchIndexer(
                self.archive, config, run_worker=self._hook_runner("bulk"), is_busy=self._bridge_busy,
                is_connected=self._profile_feed_ready, logger=LOG)
        except Exception as exc:
            self.hook_errors["search"] = f"{type(exc).__name__}: {exc}"[:300]
            LOG.exception("agentx_search unavailable")

    def start_agentx_hooks(self):
        for name in ("admin", "events", "contacts_watcher", "search_indexer"):
            hook = getattr(self, name, None)
            if hook is None:
                continue
            try:
                hook.start()
            except Exception as exc:
                self.hook_errors[name] = f"start: {type(exc).__name__}: {exc}"[:300]
                LOG.exception("agentx hook %s failed to start", name)

    def stop_agentx_hooks(self):
        for name in ("search_indexer", "contacts_watcher", "events", "admin"):
            hook = getattr(self, name, None)
            if hook is None:
                continue
            try:
                hook.stop()
            except Exception:
                LOG.exception("agentx hook %s failed to stop", name)

    def initialize_async(self):
        self.probe_expected = True
        threading.Thread(target=self._monitor_loop, name="WeixinProfileMonitor", daemon=True).start()
        self.start_agentx_hooks()

    def _mapped_weixin_dll(self, process) -> str | None:
        """Path of the Weixin.dll mapped by this process, if it is <InstallDir>\\<version>\\Weixin.dll.

        P1 2026-11-09: replaces the 4.1.15.13 pin.  Any version folder directly
        under the configured install directory counts, so keepalive stays
        healthy across Weixin auto-updates; the folder name is the build.
        """
        install_dir = os.path.normcase(os.path.realpath(str(self.weixin_executable.parent)))
        for item in process.memory_maps(grouped=True):
            path = os.path.realpath(str(item.path))
            if os.path.basename(path).casefold() != WEIXIN_DLL_NAME:
                continue
            version_dir = os.path.dirname(path)
            if (os.path.normcase(os.path.dirname(version_dir)) == install_dir
                    and WEIXIN_VERSION_DIR_RE.fullmatch(os.path.basename(version_dir))):
                return path
        return None

    def _find_exact_weixin(self) -> tuple[list[psutil.Process], list[psutil.Process]]:
        target = os.path.normcase(os.path.realpath(str(self.weixin_executable)))
        current_session = _process_session_id(os.getpid())
        matches: list[psutil.Process] = []
        candidates: list[psutil.Process] = []
        dll_by_pid: dict[int, str] = {}
        for process in psutil.process_iter(["pid", "name", "exe"]):
            try:
                name = str(process.info.get("name") or "")
                executable = process.info.get("exe")
                if name.casefold() != "weixin.exe" or not executable:
                    continue
                if os.path.normcase(os.path.realpath(str(executable))) != target:
                    continue
                process_session = _process_session_id(int(process.info["pid"]))
                if current_session is not None and process_session != current_session:
                    continue
                candidates.append(process)
                dll_path = self._mapped_weixin_dll(process)
                if dll_path is not None:
                    matches.append(process)
                    dll_by_pid[int(process.info["pid"])] = dll_path
            except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError):
                continue
        self._weixin_dll_by_pid = dll_by_pid
        return matches, candidates

    def _record_keepalive(self, action: str, process_count: int, **extra: object) -> dict[str, object]:
        self._keepalive_state = {
            "enabled": self.keep_weixin_running,
            "action": action,
            "processCount": process_count,
            "launchFailures": self._keepalive_failures,
            "checkedAt": utc_now(),
            **extra,
        }
        return dict(self._keepalive_state)

    @staticmethod
    def _hidden_startup_info():
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = getattr(subprocess, "SW_SHOWMINNOACTIVE", 7)
        return startup

    def _ensure_weixin_running(self, *, force: bool = False, manual: bool = False) -> dict[str, object]:
        """Keep exactly one local Weixin executable alive without touching profile credentials."""
        with self.command_lock:
            matches, candidates = self._find_exact_weixin()
            self._weixin_main_pid = getattr(matches[0], "pid", None) if len(matches) == 1 else None
            if len(matches) == 1:
                self._keepalive_failures = 0
                self._keepalive_next_launch = 0.0
                dll_path = self._weixin_dll_by_pid.get(self._weixin_main_pid)
                return self._record_keepalive(
                    "healthy", 1, pid=self._weixin_main_pid,
                    weixinBuild=os.path.basename(os.path.dirname(dll_path)) if dll_path else None)
            if len(matches) > 1:
                return self._record_keepalive("ambiguous-no-action", len(matches))
            if candidates:
                return self._record_keepalive("starting-or-incompatible-no-action", len(candidates))
            if not self.keep_weixin_running and not manual:
                return self._record_keepalive("disabled", 0)

            now = time.monotonic()
            if not force and now < self._keepalive_next_launch:
                return self._record_keepalive(
                    "cooldown",
                    0,
                    nextRetrySeconds=max(1, int(self._keepalive_next_launch - now)),
                )
            if not self.weixin_executable.is_file():
                self._keepalive_failures += 1
                delay = min(300, 15 * (2 ** min(self._keepalive_failures - 1, 5)))
                self._keepalive_next_launch = now + delay
                return self._record_keepalive("executable-missing", 0, nextRetrySeconds=delay)

            try:
                subprocess.Popen(
                    [str(self.weixin_executable)],
                    close_fds=True,
                    startupinfo=self._hidden_startup_info(),
                    creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
                )
                self._keepalive_next_launch = now + 15
                return self._record_keepalive("launched", 0, nextRetrySeconds=15)
            except Exception as exc:
                self._keepalive_failures += 1
                delay = min(300, 15 * (2 ** min(self._keepalive_failures - 1, 5)))
                self._keepalive_next_launch = now + delay
                LOG.exception("Weixin keepalive launch failed")
                return self._record_keepalive(
                    "launch-failed",
                    0,
                    nextRetrySeconds=delay,
                    error=type(exc).__name__,
                )

    # -- P1 2026-11-09: build identity -------------------------------------
    def _refresh_weixin_build(self) -> dict | None:
        """Update state/weixin-build.json from the keepalive-matched process.

        The sha256 of Weixin.dll is computed at most once per (build, dllPath).
        The file is rewritten when its content changes (including ``live``),
        after a failed write (retried every tick), and otherwise at most every
        WEIXIN_BUILD_REFRESH_SECONDS to advance ``checkedAt``.
        """
        pid = self._weixin_main_pid
        dll_path = self._weixin_dll_by_pid.get(pid) if pid is not None else None
        if not dll_path:
            with self._build_lock:
                self._weixin_build_live = False
                if self.weixin_build:
                    # Keep the last known build but say it is not verified now,
                    # so a reader (P7) never trusts a stale record as current.
                    record = dict(self.weixin_build)
                    record["live"] = False
                    self.weixin_build = record
                    self._persist_weixin_build_locked(record)
                return self.weixin_build
        build = os.path.basename(os.path.dirname(dll_path))
        with self._build_lock:
            previous = dict(self.weixin_build or read_json_file(WEIXIN_BUILD_PATH) or {})
            now = utc_now()
            same_build = previous.get("build") == build
            same_dll = same_build and os.path.normcase(str(previous.get("dllPath") or "")) == os.path.normcase(dll_path)
            record = dict(previous) if same_build else {}
            if not same_build:
                old_build = previous.get("build")
                if not old_build and build != LEGACY_PINNED_WECHAT_BUILD:
                    # First run of the unpinned gateway: the code it replaces
                    # was pinned to 4.1.15.13, so that is the previous build.
                    old_build = LEGACY_PINNED_WECHAT_BUILD
                record = {
                    "build": build,
                    "firstSeenAt": now,
                    "previousBuild": old_build,
                    "changedAt": now if old_build else None,
                }
                LOG.warning("Weixin build detected: %s (previous %s)", build, old_build)
            record["schema"] = 1
            record["build"] = build
            record["dllPath"] = dll_path
            record.setdefault("firstSeenAt", now)
            record.setdefault("previousBuild", None)
            record.setdefault("changedAt", None)
            if not (same_dll and previous.get("dllSha256")):
                try:
                    record["dllSha256"] = sha256_file(dll_path)
                    record.pop("dllSha256Error", None)
                except OSError as exc:
                    if not (same_dll and previous.get("dllSha256Error")):
                        record["dllSha256"] = None
                        record["dllSha256Error"] = f"{type(exc).__name__}: {exc}"[:200]
            if not (same_dll and "exeFileVersion" in previous):
                record["exeFileVersion"] = weixin_file_version(self.weixin_executable)
            exe_version = record.get("exeFileVersion")
            record["exeVersionMatchesBuild"] = (exe_version == build) if exe_version else None
            record["pid"] = pid
            record["live"] = True
            self.weixin_build = record
            self._weixin_build_live = True
            self._persist_weixin_build_locked(record)
            return record

    def _persist_weixin_build_locked(self, record: dict) -> None:
        """Write weixin-build.json when it differs from what is on disk.

        Compares against the last *successful* write, so an OSError (sharing
        violation with a reader, disk full) is retried on every tick.
        """
        def content(value):
            return {k: v for k, v in (value or {}).items() if k != "checkedAt"}

        now = time.monotonic()
        due = (self._weixin_build_written_monotonic is None
               or now - self._weixin_build_written_monotonic >= WEIXIN_BUILD_REFRESH_SECONDS)
        if not due and content(record) == content(self._weixin_build_persisted):
            return
        out = dict(record)
        out["checkedAt"] = utc_now()
        try:
            write_json_atomic(WEIXIN_BUILD_PATH, out)
        except OSError as exc:
            self._weixin_build_error = f"{type(exc).__name__}: {exc}"[:200]
            LOG.warning("weixin-build.json write failed (retried next tick): %s", self._weixin_build_error)
            return
        self._weixin_build_persisted = out
        self._weixin_build_written_monotonic = now
        self._weixin_build_error = None
        record["checkedAt"] = out["checkedAt"]

    def _build_view(self) -> dict:
        record = self.weixin_build or {}
        return {
            "build": record.get("build"),
            "live": self._weixin_build_live,
            "dllPath": record.get("dllPath"),
            "dllSha256": record.get("dllSha256"),
            "exeFileVersion": record.get("exeFileVersion"),
            "exeVersionMatchesBuild": record.get("exeVersionMatchesBuild"),
            "firstSeenAt": record.get("firstSeenAt"),
            "previousBuild": record.get("previousBuild"),
            "changedAt": record.get("changedAt"),
            "checkedAt": record.get("checkedAt"),
            "persisted": self._weixin_build_error is None,
            "error": self._weixin_build_error or record.get("dllSha256Error"),
        }

    # -- P1 2026-11-09: self-test exposure (selftest.json is written by P7) --
    def _selftest_view(self) -> tuple[dict, dict]:
        try:
            mtime = SELFTEST_PATH.stat().st_mtime
        except OSError:
            mtime = None
        cached = self._selftest_cache
        if cached is None or cached[0] != mtime:
            cached = (mtime, read_json_file(SELFTEST_PATH) if mtime is not None else None)
            self._selftest_cache = cached
        data = cached[1]
        current = (self.weixin_build or {}).get("build")
        live = bool(self._weixin_build_live and current)
        if not data:
            summary = {"present": False, "overall": None, "effectiveOverall": "unverified",
                       "finishedAt": None, "build": None,
                       "currentBuild": current, "currentBuildLive": live, "stale": True,
                       "staleReason": "no state/selftest.json yet"}
            health = {name: {"status": "unverified", "checkedAt": None, "detail": "no self-test has run"}
                      for name in SELFTEST_FEATURES}
            return summary, health
        tested = data.get("weixinBuild")
        # Review fix: an unidentified running build is unverifiable, not green.
        if not live:
            stale, stale_reason = True, "current Weixin build unknown (not identified by keepalive)"
        elif tested != current:
            stale, stale_reason = True, f"self-test ran on {tested}, Weixin is now {current}"
        else:
            stale, stale_reason = False, None
        summary = {
            "present": True,
            "overall": data.get("overall"),
            "effectiveOverall": "unverified" if stale else data.get("overall"),
            "startedAt": data.get("startedAt"),
            "finishedAt": data.get("finishedAt"),
            "trigger": data.get("trigger"),
            "build": tested,
            "currentBuild": current,
            "currentBuildLive": live,
            "stale": stale,
            "staleReason": stale_reason,
        }
        features = data.get("features") if isinstance(data.get("features"), dict) else {}
        health: dict[str, dict] = {}
        for name in list(SELFTEST_FEATURES) + sorted(set(features) - set(SELFTEST_FEATURES)):
            item = features.get(name)
            if not isinstance(item, dict):
                health[name] = {"status": "unverified", "checkedAt": None,
                                "detail": "not covered by the last self-test"}
                continue
            entry = {"status": item.get("status"), "checkedAt": item.get("checkedAt"),
                     "detail": item.get("detail")}
            if stale:
                entry["lastStatus"] = entry["status"]
                entry["status"] = "unverified"
            health[name] = entry
        return summary, health

    # -- P1 2026-11-09: native UI readiness ----------------------------------
    def native_ui_reason(self) -> str | None:
        """Why UI writes cannot run now (None when the UIA main window is attached)."""
        if self.phase == "connected":
            return None
        if self.phase != "profile_cached":
            return self.phase
        session = self.native_session or {}
        state = session.get("state")
        if state == "chat_ui" and session.get("detectionBackend") == "ocr-fallback":
            return "ocr_fallback"
        return state if state in NATIVE_UI_REASONS else "unknown"

    def _profile_feed_ready(self) -> bool:
        """Gate for the DB-only background hooks (events feed, search indexer).

        Review fix: they need the logged-in profile, not UIA, so an OCR
        fallback (UIA not attachable, account still logged in) keeps them
        running exactly as before P1. Other profile_cached causes (hidden
        window) still pause them, as before P1.
        """
        return self.phase == "connected" or self.native_ui_reason() == "ocr_fallback"

    def _after_probe(self) -> None:
        now = time.monotonic()
        hidden = (self.phase == "profile_cached"
                  and (self.native_session or {}).get("state") == "window_unavailable")
        if hidden:
            if self._ui_unavailable_since is None:
                self._ui_unavailable_since = now
                self._ui_unavailable_since_iso = utc_now()
        else:
            self._ui_unavailable_since = None
            self._ui_unavailable_since_iso = None
        state = self._self_heal_state
        if state.get("lastOutcome") == "pending" and self._self_heal_last_monotonic is not None:
            if self.phase == "connected":
                state["lastOutcome"] = "restored"
                state["outcomeAt"] = utc_now()
                LOG.warning("Weixin window self-heal: main window restored, phase connected")
            elif now - self._self_heal_last_monotonic >= SELF_HEAL_OUTCOME_SECONDS:
                state["lastOutcome"] = "no_effect"
                state["outcomeAt"] = utc_now()
                state["outcomeDetail"] = f"phase {self.phase}, nativeSession {(self.native_session or {}).get('state')}"
                LOG.warning("Weixin window self-heal had no effect: %s", state["outcomeDetail"])

    def _main_window_candidates(self, pid: int) -> list[dict]:
        rows = []
        for window in self.windows.top_level():
            if window.get("pid") != pid or window.get("owner"):
                continue
            if window.get("title") not in MAIN_WINDOW_TITLES:
                continue
            if not MAIN_WINDOW_CLASS_RE.fullmatch(str(window.get("className") or "")):
                continue
            left, top, right, bottom = (list(window.get("rect") or []) + [0, 0, 0, 0])[:4]
            if not window.get("iconic") and (right - left < MAIN_WINDOW_MIN_SIZE[0]
                                             or bottom - top < MAIN_WINDOW_MIN_SIZE[1]):
                continue
            rows.append(window)
        return rows

    def _maybe_self_heal_window(self) -> dict | None:
        """SAFE self-heal for a hidden Weixin main window (phase profile_cached).

        Preconditions: enabled; phase profile_cached because no Weixin window is
        visible (state window_unavailable); hidden for afterSeconds; no attempt
        in the last intervalSeconds (>= 600 s); no UI write running; exactly one
        Weixin process with Weixin.dll.  Action: one ShowWindowAsync on the single
        hidden top-level window of that pid titled 微信/Weixin with the
        mmui::MainWindow / Qt QWindowIcon class.  Never keyboard, never Esc,
        never focus.  Anything ambiguous is refused and recorded.
        """
        state = self._self_heal_state
        if not state.get("enabled") or self._ui_unavailable_since is None:
            return None
        if self.phase != "profile_cached" or (self.native_session or {}).get("state") != "window_unavailable":
            return None
        now = time.monotonic()
        if now - self._ui_unavailable_since < float(state["afterSeconds"]):
            return None
        if (self._self_heal_last_monotonic is not None
                and now - self._self_heal_last_monotonic < float(state["intervalSeconds"])):
            return None
        if self._ui_write_running():
            return None
        self._self_heal_last_monotonic = now
        state["attempts"] = int(state.get("attempts") or 0) + 1
        command_name = str(state["showCommand"])
        attempt: dict[str, object] = {
            "at": utc_now(),
            "pid": self._weixin_main_pid,
            "hiddenForSeconds": round(now - self._ui_unavailable_since),
            "showCommand": command_name,
        }
        try:
            if self._weixin_main_pid is None:
                attempt.update(result="refused", reason="weixin_process_not_identified")
            else:
                candidates = self._main_window_candidates(int(self._weixin_main_pid))
                attempt["candidates"] = [
                    {key: item.get(key) for key in ("hwnd", "className", "visible", "iconic", "rect")}
                    for item in candidates[:5]
                ]
                if any(item.get("visible") for item in candidates):
                    attempt.update(result="refused", reason="main_window_already_visible")
                elif not candidates:
                    attempt.update(result="refused", reason="main_window_not_found")
                elif len(candidates) > 1:
                    attempt.update(result="refused", reason="main_window_ambiguous")
                else:
                    hwnd = int(candidates[0]["hwnd"])
                    posted = self.windows.show_async(hwnd, SELF_HEAL_SHOW_COMMANDS[command_name])
                    attempt.update(hwnd=hwnd, result="posted" if posted else "show_failed")
        except Exception as exc:
            attempt.update(result="error", reason=f"{type(exc).__name__}: {exc}"[:200])
        state["lastAttempt"] = attempt
        state["lastOutcome"] = "pending" if attempt.get("result") == "posted" else attempt.get("result")
        state["outcomeAt"] = None if attempt.get("result") == "posted" else attempt["at"]
        state.pop("outcomeDetail", None)
        LOG.warning("Weixin window self-heal attempt: %s",
                    json.dumps(attempt, ensure_ascii=False, separators=(",", ":")))
        return attempt

    def _self_heal_view(self) -> dict:
        view = dict(self._self_heal_state)
        view["windowUnavailableSince"] = self._ui_unavailable_since_iso
        view["windowUnavailableSeconds"] = (
            round(time.monotonic() - self._ui_unavailable_since) if self._ui_unavailable_since is not None else None)
        return view

    def _worker(self, operation: str, payload: dict | None = None, timeout: int = 90):
        return self._run_worker(operation, payload, timeout)

    def _social_worker(self, operation: str, payload: dict, *, timeout: int, priority: str,
                       lock_wait: float):
        """Bridge worker for agentx_social with its own (shorter) lock wait."""
        with self.worker_priority(priority):
            return self._run_worker(operation, payload, timeout, priority=priority, lock_wait=lock_wait)

    @contextmanager
    def worker_priority(self, name: str):
        """Bridge-lock priority for every _worker call made by this thread inside."""
        previous = getattr(self._priority_local, "value", None)
        self._priority_local.value = name
        try:
            yield
        finally:
            self._priority_local.value = previous

    def _run_worker(self, operation: str, payload: dict | None = None, timeout: int = 90,
                    *, quiet: bool = False, priority: str | None = None, lock: bool = True,
                    lock_wait: float | None = None):
        if priority is None:
            priority = getattr(self._priority_local, "value", None) or "read"
        if operation in LOCK_FREE_WORKER_OPERATIONS:
            lock = False  # GW1: the probe never queues behind the bridge
        started = time.perf_counter()
        if not WORKER_PATH.exists():
            raise BridgeWorkerError(
                f"Missing bridge worker: {WORKER_PATH}",
                details={"stage": "worker_missing", "dispatchAttempted": False},
            )
        lock_started = time.perf_counter()
        if lock:
            wait = WORKER_LOCK_WAIT.get(priority, WORKER_LOCK_WAIT["read"])
            if lock_wait is not None:  # agentx_social keeps its whole request under the proxy timeout
                wait = min(wait, float(lock_wait))
            if isinstance(self.worker_lock, PriorityWorkerLock):
                acquired = self.worker_lock.acquire(timeout=wait, priority=priority)
            else:  # tests may swap in a plain Lock
                acquired = self.worker_lock.acquire(timeout=min(wait, max(1, timeout)))
        else:
            acquired = True
        lock_wait_ms = round((time.perf_counter() - lock_started) * 1000)
        if not acquired:
            raise BridgeWorkerError(
                "Timed out waiting for the gateway worker lock",
                details={"stage": "gateway_lock", "dispatchAttempted": False,
                         "priority": priority},
            )
        process_started = None
        try:
            env = os.environ.copy()
            env["WECHAT_GATEWAY_HOME"] = str(RUNTIME_HOME)
            env["PYTHONUTF8"] = "1"
            process_started = time.perf_counter()
            try:
                proc = subprocess.run(
                    [sys.executable, str(WORKER_PATH), operation],
                    input=json.dumps(payload or {}, ensure_ascii=False),
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    timeout=timeout,
                    env=env,
                    cwd=str(WORKER_PATH.parent),
                )
            except subprocess.TimeoutExpired as exc:
                timing = {
                    "operation": operation, "outcome": "timeout",
                    "lockWaitMs": lock_wait_ms,
                    "processMs": round((time.perf_counter() - process_started) * 1000),
                    "totalMs": round((time.perf_counter() - started) * 1000),
                    "completedAt": utc_now(),
                }
                if quiet:
                    self.last_hook_timing = timing
                else:
                    self.last_worker_timing = timing
                raise BridgeWorkerError(
                    f"Bridge operation timed out after {timeout}s",
                    details={"stage": "worker_timeout", "dispatchAttempted": None},
                ) from exc
            except OSError as exc:
                raise BridgeWorkerError(
                    f"Bridge process did not start: {exc}",
                    details={"stage": "worker_start", "dispatchAttempted": False},
                ) from exc
            line = next((row for row in reversed(proc.stdout.splitlines()) if row.startswith(RESULT_PREFIX)), None)
            if not line:
                raise BridgeWorkerError(
                    f"Bridge returned no result (exit={proc.returncode}): {proc.stderr[-1200:]}",
                    details={"stage": "worker_result", "dispatchAttempted": None},
                )
            result = json.loads(line[len(RESULT_PREFIX):])
            if not result.get("ok"):
                raise BridgeWorkerError(
                    result.get("error") or "WeChat profile bridge failed",
                    details=result.get("data") or {},
                )
            data = result.get("data")
            timing = {
                "operation": operation,
                "outcome": "ok",
                "lockWaitMs": lock_wait_ms,
                "processMs": round((time.perf_counter() - process_started) * 1000),
                "totalMs": round((time.perf_counter() - started) * 1000),
                "bridge": (data or {}).get("timings", {}) if isinstance(data, dict) else {},
                "completedAt": utc_now(),
            }
            if quiet:
                self.last_hook_timing = timing
                return data
            self.last_worker_timing = timing
            LOG.info(
                "Bridge operation=%s lockWaitMs=%s processMs=%s timings=%s",
                operation,
                lock_wait_ms,
                round((time.perf_counter() - process_started) * 1000),
                json.dumps((data or {}).get("timings", {}), ensure_ascii=False, separators=(",", ":"))
                if isinstance(data, dict) else "{}",
            )
            return data
        except BridgeWorkerError as exc:
            timing = {
                "operation": operation,
                "outcome": str(exc.details.get("stage") or "error"),
                "lockWaitMs": lock_wait_ms,
                "processMs": round((time.perf_counter() - process_started) * 1000)
                if process_started is not None else 0,
                "totalMs": round((time.perf_counter() - started) * 1000),
                "completedAt": utc_now(),
            }
            if quiet:
                self.last_hook_timing = timing
            else:
                self.last_worker_timing = timing
                LOG.warning(
                    "Bridge failed operation=%s stage=%s lockWaitMs=%s processMs=%s error=%s",
                    operation,
                    timing["outcome"],
                    lock_wait_ms,
                    timing["processMs"],
                    str(exc)[:240],
                )
            raise
        finally:
            if lock:
                self.worker_lock.release()

    def _refresh_connection_state(self):
        """GW1 login/account probe.

        Fix 2026-10-28: the probe reads only process/window state and account
        directories (no decrypted profile, no clicks), so it runs without the
        bridge lock and never waits behind long reads; the bridge process also
        skips its file lock for it.  Every finished probe stamps last_probe_at.
        """
        if not self.probe_lock.acquire(blocking=False):
            return None  # a probe is already running
        started = time.monotonic()
        try:
            result = self._refresh_connection_state_locked()
            try:
                self._after_probe()
            except Exception:
                LOG.exception("post-probe bookkeeping failed")
            return result
        finally:
            self.last_probe_ms = int((time.monotonic() - started) * 1000)
            self.probe_lock.release()

    def _ui_write_running(self) -> bool:
        return (self.send_in_progress.is_set() or self.group_in_progress.is_set()
                or self.agentx_in_progress.is_set())

    def _refresh_connection_state_locked(self):
        try:
            probe = self._worker("probe", timeout=20)
            accounts = probe.get("accounts") or []
            cached_accounts = probe.get("cachedAccounts") or []
            session = probe.get("nativeSession") if isinstance(probe.get("nativeSession"), dict) else {}
            self.native_session = {
                key: session.get(key) for key in (
                    "state", "detectionBackend", "windowVisible", "windowMinimized", "markers", "ocrWordCount")
                if key in session
            }
            self.native_session["checkedAt"] = utc_now()
            if accounts and session.get("detectionBackend") == "ocr-fallback":
                # P1 2026-11-09: OCR saw text but UIA could not attach to
                # mmui::MainWindow, so every UI write would fail at uia_attach.
                # Never report that as connected (11-06..11-08 outage lesson).
                self._ocr_fallback_streak += 1
                self.native_session["ocrFallbackStreak"] = self._ocr_fallback_streak
                if (self.phase == "connected"
                        and self._ocr_fallback_streak < OCR_FALLBACK_DOWNGRADE_PROBES):
                    # Review fix: one slow/contended UIA attach must not flip
                    # the phase; writes meanwhile still fail closed at uia_attach.
                    self.account = accounts[0].get("wxid") or self.account
                    self.last_probe_at = time.time()
                    self.last_probe_ok = True
                    self.last_probe_error = "deferred-downgrade-ocr-fallback"
                    return probe
                cached_accounts = cached_accounts or accounts
                accounts = []
            else:
                self._ocr_fallback_streak = 0
            account = (
                accounts[0].get("wxid") if accounts
                else cached_accounts[0].get("wxid") if cached_accounts else None
            )
            if (not accounts and self.phase == "connected" and self._ui_write_running()
                    and self._probe_downgrades < 3):
                # A UI write may briefly hide the main window from UIA; keep
                # "connected" for up to 3 probes (~45 s) while it runs.
                self._probe_downgrades += 1
                self.account = account or self.account
                self.last_probe_at = time.time()
                self.last_probe_ok = True
                self.last_probe_error = "deferred-downgrade-during-ui-write"
                return probe
            self._probe_downgrades = 0
            self.account = account
            self.last_probe_at = time.time()
            self.last_probe_ok = bool(accounts)
            self.last_probe_error = None
            if accounts:
                self.phase = "connected"
                self.last_error = None
            elif cached_accounts:
                # The encrypted local profile remains readable even when the
                # native Weixin window is hidden or attached to another
                # desktop.  Keep reads available, but reserve UI writes for
                # the fully attached `connected` phase.
                self.phase = "profile_cached"
                self.last_error = None
            elif probe.get("processRunning"):
                self.phase = "awaiting_scan"
                self.last_error = None
            else:
                self.phase = "launching_wechat"
            return probe
        except Exception as exc:
            self.phase = "error"
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.last_probe_ok = False
            self.last_probe_error = self.last_error[:300]
            LOG.exception("Profile state refresh failed")
            return None

    def _monitor_loop(self):
        while not self.stop_event.is_set():
            try:
                expired = self.archive.expire_stale_pending()
                if expired:
                    LOG.warning("Recovered %s stale pending outbound request(s)", expired)
                self._ensure_weixin_running()
                try:
                    self._refresh_weixin_build()
                except Exception:
                    LOG.exception("Weixin build identification failed")
                # GW1 fix: never skipped while the bridge is busy (lock-free probe)
                self._refresh_connection_state()
                try:
                    self._maybe_self_heal_window()
                except Exception:
                    LOG.exception("Weixin window self-heal check failed")
            except Exception:
                LOG.exception("profile monitor tick failed")
            if self.stop_event.wait(self.monitor_interval):
                break

    def status(self, full: bool = False):
        """/health and /v1/status (unauthenticated) when full=False.

        Review fix: the public view drops free-text self-test details, the DLL
        path and window/process identifiers; /v1/capabilities (authenticated)
        calls status(full=True) and exposes them.
        """
        keepalive = dict(self._keepalive_state)
        if self._keepalive_next_launch > time.monotonic():
            keepalive["nextRetrySeconds"] = max(1, int(self._keepalive_next_launch - time.monotonic()))
        build = self._build_view()
        reason = self.native_ui_reason()
        selftest, feature_health = self._selftest_view()
        self_heal = self._self_heal_view()
        if not full:
            build = {k: v for k, v in build.items() if k != "dllPath"}
            feature_health = {
                name: {k: v for k, v in entry.items() if k in ("status", "lastStatus", "checkedAt")}
                for name, entry in feature_health.items()
            }
            if isinstance(self_heal.get("lastAttempt"), dict):
                self_heal["lastAttempt"] = {k: v for k, v in self_heal["lastAttempt"].items()
                                            if k not in ("pid", "hwnd", "candidates")}
        return {
            "ok": self.phase != "error",
            "service": "wechat-local-gateway",
            "version": APP_VERSION,
            "bridgeVersion": BRIDGE_VERSION,
            # P1 2026-11-09: the detected running build (no longer a pin).
            "expectedWeChatVersion": build.get("build"),
            "weixinBuild": build.get("build"),
            "buildChangedAt": build.get("changedAt"),
            "weixinBuildInfo": build,
            "profileSource": "xwechat_files",
            "connection": self.phase,
            "qrAvailable": False,
            "qrLocation": "native-weixin-window" if self.phase == "awaiting_scan" else None,
            "account": mask_identifier(self.account),
            "receiving": self.phase in {"connected", "profile_cached"},
            "nativeUiReady": self.phase == "connected",
            "nativeUiReason": reason,
            "nativeUiReasonDetail": NATIVE_UI_REASONS.get(reason, reason) if reason else None,
            "detectionBackend": (self.native_session or {}).get("detectionBackend"),
            "nativeSession": dict(self.native_session or {}),
            "windowSelfHeal": self_heal,
            "selftest": selftest,
            "featureHealth": feature_health,
            "startedAt": self.started_at,
            "lastError": self.last_error,
            "bridgeBusy": self.worker_lock.locked(),
            "workerLock": self.worker_lock.snapshot() if isinstance(self.worker_lock, PriorityWorkerLock) else None,
            "lastProbeAt": datetime.fromtimestamp(self.last_probe_at, timezone.utc).isoformat()
            if self.last_probe_at else None,
            "lastProbeAgeSeconds": round(time.time() - self.last_probe_at, 1) if self.last_probe_at else None,
            "lastProbeOk": self.last_probe_ok,
            "sendInProgress": self.send_in_progress.is_set(),
            "groupInProgress": self.group_in_progress.is_set(),
            "agentxUiInProgress": self.agentx_in_progress.is_set(),
            "monitorIntervalSeconds": self.monitor_interval,
            "lastWorkerTiming": self.last_worker_timing,
            "keepalive": keepalive,
            "archive": self.archive.counts(),
            **self._agentx_status(),
        }

    def _agentx_status(self) -> dict:
        out: dict[str, object] = {}
        admin = getattr(self, "admin", None)
        try:
            out["writesPaused"] = bool(admin.writes_state().get("paused")) if admin else None
        except Exception:
            out["writesPaused"] = None
        events = getattr(self, "events", None)
        out["events"] = events.status() if events is not None else None
        watcher = getattr(self, "contacts_watcher", None)
        out["contactsWatcher"] = watcher.status() if watcher is not None else None
        indexer = getattr(self, "search_indexer", None)
        if indexer is not None:
            try:
                info = agentx_module("agentx_search").index_status(indexer.path)
                out["search"] = {k: info.get(k) for k in ("state", "rows", "lagSeconds", "stale", "syncedAt")}
            except Exception as exc:
                out["search"] = {"state": "error", "error": type(exc).__name__}
        else:
            out["search"] = None
        out["lastHookTiming"] = getattr(self, "last_hook_timing", {})
        out["hookErrors"] = getattr(self, "hook_errors", {})
        return out

    def capabilities(self, auth_role: str | None = None):
        current = self.status(full=True)
        read_ready = current["connection"] in {"connected", "profile_cached"}
        native_write_ready = (
            current["connection"] == "connected"
            and self.allow_legacy_ui_writes
        )
        agentx_ui_present = (WORKER_PATH.parent / "agentx_ui.py").exists()
        admin = getattr(self, "admin", None)
        events = getattr(self, "events", None)
        indexer = getattr(self, "search_indexer", None)
        gated_ui_ready = bool(native_write_ready and agentx_ui_present and admin is not None)
        payload = {
            "api": {
                "read": read_ready,
                "write": native_write_ready,
                "writeEndpoints": True,
                "readOnlyBearer": True,
                "authentication": "Bearer",
                "callerScope": auth_role,
                "callerCanWrite": bool(auth_role == "full" and native_write_ready),
            },
            "profile": {
                "read": read_ready,
                "source": "xwechat_files",
                "connection": current["connection"],
            },
            "read": {
                "self": read_ready,
                "contacts": read_ready,
                "chats": read_ready,
                "history": read_ready,
                "recent": read_ready,
                "groups": read_ready,
                "groupMembers": read_ready,
                "files": read_ready,
                "search": read_ready,
                "media": read_ready,
                "people": read_ready,
                "pins": read_ready,
                "unreplied": read_ready,
                "stats": read_ready,
                "historyBeforeSeq": read_ready,
                # wave 2 (2026-10-28)
                "events": read_ready and events is not None,
                "eventsLongPoll": bool(read_ready and events is not None and events.state.get("running")),
                "filehelperCommands": read_ready and events is not None,
                "unrepliedExt": read_ready,
                "historyEnrich": read_ready,
                "groupNicknames": read_ready,
                "peoplePaging": read_ready,
                "peopleDays7": read_ready,
                "contactsExport": read_ready,
                "contactsExportPhones": read_ready,
                "contactsDiff": read_ready,
                "contactsChanges": read_ready,
                "contactsOrigin": read_ready,
                "contactsOrigins": read_ready,
                "searchIndex": indexer is not None,
                "searchStatus": indexer is not None,
                "health": admin is not None,
                "ops": True,
                "jobs": admin is not None,
                "quota": admin is not None,
                "messagesReadback": read_ready and admin is not None,
                "remarkCapabilities": read_ready,
                "managedLabels": True,
            },
            "write": {
                "text": native_write_ready,
                "groups": native_write_ready,
                "pin": native_write_ready and agentx_ui_present,
                "remark": native_write_ready and agentx_ui_present,
                "labels": gated_ui_ready,
                "phone": gated_ui_ready,
                "labelCreate": gated_ui_ready,
                "mute": gated_ui_ready,
                "textAt": gated_ui_ready,
                "textAtLiveVerified": False,
                "contactsSnapshot": read_ready,
                "searchReindex": indexer is not None,
                "writesKillSwitch": admin is not None,
                "jobs": admin is not None and self.allow_legacy_ui_writes,
                "agentxUiModule": agentx_ui_present,
                "admissionControl": "agentx-admin" if admin is not None else "unavailable-writes-refused",
                "userCommandOnly": {
                    "paths": sorted(USER_COMMAND_PATHS),
                    "confirmation": USER_COMMAND_CONFIRMATION,
                    "muteAlsoNeeds": "userCommandSeq",
                    "queueable": False,
                },
                "labelWrites": "managed label ids only; allowExisting=true (direct full-key request) for others",
                "files": native_write_ready,
                "images": native_write_ready,
                "fileExtensions": sorted(FILE_SEND_EXTENSIONS),
                "imageExtensions": sorted(FILE_SEND_IMAGE_EXTENSIONS),
                "backend": "native-weixin-uia-windowmessage"
                if native_write_ready else None,
                "legacyUiWriterEnabled": self.allow_legacy_ui_writes,
                "protocolBackendRequired": not self.allow_legacy_ui_writes,
                "reason": None if native_write_ready else (
                    "legacy UI writer disabled; authenticated protocol860 background backend is required"
                    if not self.allow_legacy_ui_writes else
                    "native Weixin session is unavailable; protocol headless backend is not authenticated"
                    + (f" ({current.get('nativeUiReason')}: {current.get('nativeUiReasonDetail')})"
                       if current.get("nativeUiReason") else "")
                ),
                "nativeUiReason": current.get("nativeUiReason"),
                "detectionBackend": current.get("detectionBackend"),
                "usesHostMouse": False,
                "usesHostKeyboard": False,
                "usesClipboard": False,
            },
        }
        if admin is not None:
            try:
                payload.update(admin.capabilities())
            except Exception:
                LOG.exception("admin capabilities failed")
        social = getattr(self, "social", None)
        if social is not None:
            try:
                caps = social.capabilities()
                for name in ("friendAdd", "groupInvite"):
                    payload["write"][name] = dict(caps[name], enabled=bool(caps[name]["enabled"] and gated_ui_ready))
                payload["socialLimits"] = caps["socialLimits"]
            except Exception:
                LOG.exception("social capabilities failed")
        else:
            payload["write"]["friendAdd"] = payload["write"]["groupInvite"] = False
        if indexer is not None:
            try:
                payload.update(indexer.capabilities())
            except Exception:
                payload["search"] = {"engine": "fts5-trigram", "indexState": "error"}
        payload["events"] = {
            "cursor": "integer ledger seq (afterSeq/nextSeq), stable across restarts; identity ledgerId",
            "maxWaitSeconds": 50,
            "msgId": "<chatId>/<shardNo>/<local_id>",
            "running": bool(events is not None and events.state.get("running")),
        }
        try:
            contacts = agentx_module("agentx_contacts")
            payload["contacts"] = {"module": contacts.MODULE_VERSION, "pageLimitMax": contacts.MAX_PAGE,
                                   "days7Tz": contacts.DEFAULT_TZ, "changeRetentionDays": contacts.RETENTION_DAYS,
                                   "sceneLabels": {str(k): v for k, v in contacts.SCENE_LABELS.items()}}
        except Exception:
            payload["contacts"] = None
        payload["labels"] = {"managedIds": self.managed_labels.ids(),
                             "frozenIds": sorted(AGENTX_FROZEN_LABEL_IDS)}
        # P1 2026-11-09: build identity, detection backend and self-test health.
        payload["weixinBuild"] = current.get("weixinBuild")
        payload["buildChangedAt"] = current.get("buildChangedAt")
        payload["weixinBuildInfo"] = current.get("weixinBuildInfo")
        payload["nativeUiReady"] = current.get("nativeUiReady")
        payload["nativeUiReason"] = current.get("nativeUiReason")
        payload["detectionBackend"] = current.get("detectionBackend")
        payload["selftest"] = current.get("selftest")
        payload["featureHealth"] = current.get("featureHealth")
        payload["windowSelfHeal"] = current.get("windowSelfHeal")
        return payload

    def qr_png(self) -> bytes:
        raise ValueError("The current QR is displayed in the native Weixin window")

    def refresh_login_qr(self):
        if self.phase == "connected":
            raise ValueError("WeChat is already connected")
        keepalive = self._ensure_weixin_running(force=True, manual=True)
        if keepalive.get("action") in {"launch-failed", "executable-missing", "ambiguous-no-action"}:
            raise RuntimeError(f"Weixin launch state: {keepalive.get('action')}")
        time.sleep(1)
        self._refresh_connection_state()
        return self.status()

    def _require_connected(self):
        if self.phase != "connected" and not self._recent_ocr_fallback_probe():
            self._refresh_connection_state()
        if self.phase not in {"connected", "profile_cached"}:
            raise RuntimeError("WeChat is not logged in yet; scan the native Weixin QR first")

    def _recent_ocr_fallback_probe(self) -> bool:
        """Review fix: under an OCR fallback the profile is logged in and a
        re-probe (subprocess + screenshot OCR) per read only adds latency;
        rely on the monitor's probe while it is younger than one interval."""
        return (self.native_ui_reason() == "ocr_fallback" and self.last_probe_at is not None
                and time.time() - self.last_probe_at < self.monitor_interval)

    def self_info(self):
        self._require_connected()
        return self._worker("self")

    def contacts(self, query: str | None, limit: int):
        self._require_connected()
        return self._worker("contacts", {"query": query, "limit": limit})

    def databases(self):
        self._require_connected()
        rows = self._worker("databases")
        self.database_count = len(rows)
        return rows

    def history(self, chat_id: str | None, query: str | None, before: int | None, after: int | None, limit: int, cursor: str | None = None, before_seq: str | None = None):
        self._require_connected()
        payload = {"chatId": chat_id, "query": query, "before": before, "after": after, "limit": limit, "cursor": cursor}
        if before_seq not in (None, ""):
            payload["beforeSeq"] = before_seq
        return self._worker("history_page", payload)

    # -- wechat-agent reads (2026-10-27) ------------------------------------
    def people(self, query: str | None, username: str | None, limit: int,
               friends_only: bool, with_stats: bool):
        query = str(query or "").strip()
        if len(query) > 64:
            raise ValueError("q must be at most 64 characters")
        username = agentx_exact_id(username, "username", required=False)
        self._require_connected()
        return self._worker("agentx_people", {
            "q": query, "username": username, "limit": limit,
            "friendsOnly": friends_only, "withStats": with_stats,
        }, timeout=120)

    def pins(self, with_stats: bool = True):
        self._require_connected()
        return self._worker("agentx_pins", {"withStats": with_stats}, timeout=120)

    def unreplied(self, min_hours: float, max_days: float, include_groups: bool, limit: int):
        if min_hours * 3600 >= max_days * 86400:
            raise ValueError("minHours must be shorter than maxDays")
        self._require_connected()
        return self._worker("agentx_unreplied", {
            "minHours": min_hours, "maxDays": max_days,
            "includeGroups": include_groups, "limit": limit,
        }, timeout=150)

    def stats(self, chat_id: str | None):
        chat_id = agentx_exact_id(chat_id, "chatId", required=False)
        self._require_connected()
        return self._worker("agentx_stats", {"chatId": chat_id}, timeout=150)

    # -- wechat-agent native UI writes (2026-10-27) -------------------------
    @staticmethod
    def _agentx_normalize(operation: str, body: dict, *, direct: bool = True) -> tuple[str, dict]:
        def text_field(name: str, value, limit: int, *, required: bool,
                       multiline: bool = False) -> str | None:
            if value is None:
                if required:
                    raise ValueError(f"{name} is required")
                return None
            if not isinstance(value, str):
                raise ValueError(f"{name} must be a string")
            if len(value) > limit:
                raise ValueError(f"{name} must be at most {limit} characters")
            forbidden = AGENTX_MULTILINE_FORBIDDEN if multiline else AGENTX_TEXT_FORBIDDEN
            if forbidden.search(value):
                raise ValueError(f"{name} must not contain control characters"
                                 + ("" if multiline else " or line breaks"))
            return value

        def bool_field(name: str) -> bool:
            value = body.get(name, False)
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be JSON true or false")
            return value

        def string_list(name: str, *, limit: int, required: bool = False,
                        pattern=None) -> list | None:
            value = body.get(name)
            if value is None:
                if required:
                    raise ValueError(f"{name} is required")
                return None
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ValueError(f"{name} must be a list of strings")
            if len(value) > limit:
                raise ValueError(f"{name} has more than {limit} entries")
            for item in value:
                if not item or len(item) > 64 or AGENTX_TEXT_FORBIDDEN.search(item):
                    raise ValueError(f"{name} has an empty, too long or control-character entry")
                if pattern is not None and not pattern.fullmatch(item):
                    raise ValueError(f"{name} has an invalid entry")
            return list(value)

        def person(field: str) -> str:
            target = agentx_exact_id(body.get(field), field)
            if target.endswith("@chatroom"):
                raise ValueError(f"{field} must be one contact, not a group")
            return target

        if operation == "pin":
            target = agentx_exact_id(body.get("chatId"), "chatId")
            pinned = body.get("pinned")
            if not isinstance(pinned, bool):
                raise ValueError("pinned must be JSON true or false")
            return target, {"chatId": target, "pinned": pinned}
        if operation == "mute":
            target = agentx_exact_id(body.get("chatId"), "chatId")
            muted = body.get("muted")
            if not isinstance(muted, bool):
                raise ValueError("muted must be JSON true or false")
            command = str(body.get("userCommandSeq") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9:._-]{1,40}", command):
                raise ValueError("mute only runs on an explicit user command (userCommandSeq)")
            return target, {"chatId": target, "muted": muted, "explicitUserCommand": True,
                            "userCommandSeq": command}
        if operation == "labels":
            target = person("username")
            add = string_list("add", limit=20) or []
            remove = string_list("remove", limit=20) or []
            if not add and not remove:
                raise ValueError("add or remove must name at least one label")
            normalized = {"username": target, "add": add, "remove": remove,
                          "allowMarkRead": bool_field("allowMarkRead")}
            expected = string_list("expectedLabels", limit=50)
            if expected is not None:
                normalized["expectedLabels"] = expected
            if bool_field("allowExisting"):
                if not direct:
                    raise ValueError("allowExisting is accepted only on a direct full-key request, "
                                     "never from the job queue")
                normalized["allowExisting"] = True
            return target, normalized
        if operation == "phone":
            target = person("username")
            phones = string_list("phones", limit=5, required=True, pattern=PHONE_RE)
            normalized = {"username": target, "phones": phones,
                          "allowMarkRead": bool_field("allowMarkRead")}
            expected = string_list("expectedPhones", limit=5, pattern=PHONE_RE)
            if expected is not None:
                normalized["expectedPhones"] = expected
            return target, normalized
        if operation == "labelCreate":
            name = text_field("name", body.get("name"), 32, required=True)
            if not name.strip() or name != name.strip():
                raise ValueError("name must be non-empty without leading/trailing spaces")
            via = person("viaUsername")
            return "label:" + name, {"name": name, "viaUsername": via,
                                     "allowMarkRead": bool_field("allowMarkRead")}
        if operation == "sendAt":
            group = agentx_exact_id(body.get("groupId"), "groupId")
            if not group.endswith("@chatroom"):
                raise ValueError("groupId must be an exact chatroom id")
            text = text_field("text", body.get("text"), 2000, required=True)
            if not text.strip():
                raise ValueError("text must not be empty")
            users = string_list("atUsernames", limit=10, required=True, pattern=AGENTX_ID_RE)
            if not users or len(set(users)) != len(users):
                raise ValueError("atUsernames must be 1-10 distinct usernames")
            return group, {"groupId": group, "text": text, "atUsernames": users,
                           "acceptUnverifiedUi": bool_field("acceptUnverifiedUi")}
        if operation != "remark":
            raise ValueError(f"unknown write operation {operation!r}")
        target = agentx_exact_id(body.get("username"), "username")
        if target.endswith("@chatroom"):
            raise ValueError("remark targets one contact, not a group")
        allow_mark_read = body.get("allowMarkRead", False)
        if not isinstance(allow_mark_read, bool):
            raise ValueError("allowMarkRead must be JSON true or false")
        normalized = {
            "username": target,
            "remark": text_field("remark", body.get("remark"), 100, required=True),
            "description": text_field("description", body.get("description"), 500,
                                      required=False, multiline=True),
            "expectedRemark": text_field("expectedRemark", body.get("expectedRemark"), 100,
                                         required=False, multiline=True),
            "expectedDescription": text_field("expectedDescription", body.get("expectedDescription"),
                                              500, required=False, multiline=True),
            # agentx_ui opens the contact's chat to reach the remark dialog;
            # with unread messages it refuses unless the caller allows that
            # opening to mark them read.
            "allowMarkRead": allow_mark_read,
        }
        if normalized["expectedDescription"] is None:
            # keep wave-1 idempotency hashes stable for requests without it
            normalized.pop("expectedDescription")
        return target, normalized

    @staticmethod
    def _agentx_response(record: dict, *, replayed: bool) -> tuple[int, dict]:
        detail = dict(record.get("detail") or {})
        status = str(record.get("status") or "")
        detail.setdefault("verified", status == "verified")
        payload = {
            **detail,
            "status": status,
            "replayed": replayed,
            "idempotencyKey": record.get("idempotency_key"),
            "operation": record.get("operation"),
            "attemptCount": record.get("attempt_count"),
        }
        code = AGENTX_HTTP_STATUS.get(status, 200)
        override = detail.get("httpStatus")
        if status != "verified" and isinstance(override, int) and 400 <= override <= 599:
            code = override
        return code, payload

    def agentx_write(self, operation: str, body: dict, idempotency_key: str, *,
                     direct: bool = True) -> tuple[int, dict]:
        """Native UI writes (AGENTX_WRITE_PATHS) with an idempotency ledger.

        ``direct`` is False for the job queue: it never honours allowExisting.
        """
        if not re.fullmatch(r"[A-Za-z0-9._:-]{16,200}", idempotency_key or ""):
            raise ValueError("A 16 to 200 character Idempotency-Key is required")
        target, normalized = self._agentx_normalize(operation, body, direct=direct)
        try:
            prior, should_run = self.archive.begin_agentx(idempotency_key, operation, target, normalized)
        except AgentxKeyConflict as exc:
            return 409, {"error": str(exc), "status": "key_conflict",
                         "idempotencyKey": idempotency_key, "verified": False}
        if not should_run:
            return self._agentx_response(self.archive.get_agentx(idempotency_key), replayed=True)
        return self._run_agentx(operation, normalized, idempotency_key)

    def _run_agentx(self, operation: str, payload: dict, idempotency_key: str) -> tuple[int, dict]:
        # A group @-send is a message send: serialize it with plain sends.
        outer = self.send_lock if operation == "sendAt" else contextlib_nullcontext()
        with outer, self.agentx_lock:
            self.agentx_in_progress.set()
            if operation == "sendAt":
                self.send_in_progress.set()
            stage = "connection_preflight"
            try:
                if not self.allow_legacy_ui_writes:
                    raise BridgeWorkerError(
                        "Native UI writes are disabled (allowLegacyUiWrites=false)",
                        details={"stage": "backend_gate", "dispatchAttempted": False},
                    )
                self._require_connected()
                if self.phase != "connected":
                    raise BridgeWorkerError(
                        "Native Weixin UI session is unavailable; profile reads remain available",
                        details={"stage": "connection_preflight", "dispatchAttempted": False},
                    )
                stage = "bridge_worker"
                worker_payload = payload
                if operation == "labels":
                    worker_payload = dict(payload, managedLabelIds=self.managed_labels.ids())
                with self.worker_priority("send" if operation == "sendAt" else "ui"):
                    result = self._worker(
                        AGENTX_WORKER_OPERATIONS[operation],
                        worker_payload,
                        timeout=AGENTX_WORKER_TIMEOUTS.get(operation, AGENTX_UI_TIMEOUT),
                    )
                if not isinstance(result, dict):
                    result = {"result": result}
                http_status = result.get("httpStatus") if isinstance(result.get("httpStatus"), int) else None
                if result.get("notInSessionList") and http_status is None:
                    result["httpStatus"] = http_status = 404
                if result.get("conflict"):
                    status, code = "conflict", 3
                elif result.get("verified"):
                    status, code = "verified", 0
                elif result.get("dispatchAttempted") is not True and http_status in (403, 404, 422):
                    status, code = "rejected", 4
                elif result.get("dispatchAttempted") is False:
                    status, code = "failed_retryable", 1
                else:
                    status, code = "indeterminate", 2
                if (operation == "labelCreate" and result.get("created")
                        and isinstance(result.get("labelId"), int)):
                    self.managed_labels.add(result["labelId"], str(payload.get("name") or ""),
                                            f"POST /v1/labels {idempotency_key}")
                    result["managed"] = True
                record = self.archive.update_agentx(idempotency_key, status, code, result)
                if status == "verified" and operation == "sendAt" and self.events is not None:
                    self.events.trigger()
                return self._agentx_response(record, replayed=False)
            except BridgeWorkerError as exc:
                attempted = exc.details.get("dispatchAttempted")
                status = "failed_retryable" if attempted is False else "indeterminate"
                if attempted is False and exc.details.get("stage") in AGENTX_REJECT_STAGES:
                    status = "rejected"
                detail = {"error": str(exc), "stage": exc.details.get("stage"),
                          "dispatchAttempted": attempted, "verified": False, "bridge": exc.details}
                if exc.details.get("stage") == "writes_paused":
                    detail["httpStatus"] = 423
                record = self.archive.update_agentx(
                    idempotency_key, status, {"failed_retryable": 1, "rejected": 4}.get(status, 2),
                    detail,
                )
                return self._agentx_response(record, replayed=False)
            except Exception as exc:
                status = "failed_retryable" if stage == "connection_preflight" else "indeterminate"
                record = self.archive.update_agentx(
                    idempotency_key, status, 1 if status == "failed_retryable" else 2,
                    {"error": f"{type(exc).__name__}: {exc}", "stage": stage,
                     "dispatchAttempted": False if stage == "connection_preflight" else None,
                     "verified": False},
                )
                LOG.exception("Unexpected native UI write failure")
                return self._agentx_response(record, replayed=False)
            finally:
                self.agentx_in_progress.clear()
                if operation == "sendAt":
                    self.send_in_progress.clear()

    def verify_user_command(self, normalized: dict, idempotency_key: str):
        """GW24 (fix 2026-10-28): a mute runs only on the owner's own filehelper command.

        The seq must be a hand-typed /免打扰 or /取消免打扰 (not a gateway send),
        at most 10 minutes old, naming this chat, and not used by another write.
        Returns None (go on) or (status, payload).  A replay of an already
        recorded idempotency key is let through: it never touches the UI again.
        """
        try:
            self.archive.get_agentx(idempotency_key)
            return None
        except KeyError:
            pass
        seq = str(normalized.get("userCommandSeq") or "")
        chat = str(normalized.get("chatId") or "")
        try:
            with self.worker_priority("ui"):
                check = self._worker("agentx_command_check", {
                    "seq": seq, "chatId": chat, "muted": bool(normalized.get("muted")),
                    "maxAgeSeconds": 600}, timeout=30)
        except BridgeWorkerError as exc:
            return 503, {"error": f"could not verify the user command: {exc}",
                         "status": "failed_retryable", "dispatchAttempted": False}
        if not isinstance(check, dict) or not check.get("ok"):
            reason = (check or {}).get("reason") if isinstance(check, dict) else "no result"
            return 403, {"error": "mute runs only on your own /免打扰 or /取消免打扰 command: "
                                  + str(reason),
                         "status": "rejected", "blockedBy": "userCommand",
                         "dispatchAttempted": False, "verified": False}
        return None

    def agentx_op_status(self, idempotency_key: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9._:-]{16,200}", idempotency_key or ""):
            raise ValueError("A 16 to 200 character idempotency key is required")
        record = self.archive.get_agentx(idempotency_key)
        return {
            "idempotencyKey": record.get("idempotency_key"),
            "operation": record.get("operation"),
            "target": record.get("target"),
            "status": record.get("status"),
            "resultCode": record.get("result_code"),
            "createdAt": record.get("created_at"),
            "completedAt": record.get("completed_at"),
            "updatedAt": record.get("updated_at"),
            "attemptCount": record.get("attempt_count"),
            "result": record.get("detail"),
        }

    # -- wechat-agent wave 2 reads (2026-10-28) ---------------------------
    def events_read(self, query: dict) -> dict:
        """GET /v1/events (GW3): long-poll the in-process ledger; no bridge lock while waiting."""
        if self.events is not None:
            return self.events.read(query)
        self._require_connected()
        return self._worker("agentx_events", dict(query), timeout=45)

    def filehelper_commands(self, query: dict) -> dict:
        """GET /v1/filehelper/commands (GW4) with optional wait (<=50 s) on the event feed."""
        events_module = agentx_module("agentx_events")
        after = query.get("afterSeq")
        events_module.parse_cursor(after)  # ValueError -> 400
        payload = {"afterSeq": after if after not in (None, "") else None,
                   "limit": bounded_int(query.get("limit"), 50, 1, 200),
                   "all": query_flag(query.get("all"), False)}
        wait = bounded_float(query.get("wait"), 0.0, 0.0, 50.0)
        started = time.monotonic()
        deadline = started + wait
        head = None
        if wait > 0 and self.events is not None and payload["afterSeq"] is not None:
            head = self.events.read({"chatId": "filehelper", "wait": 0, "limit": 1}).get("headSeq")
        self._require_connected()
        while True:
            result = self._worker("agentx_filehelper_commands", payload, timeout=30)
            remaining = deadline - time.monotonic()
            if (result.get("data") or remaining < 0.5 or self.events is None
                    or payload["afterSeq"] is None):
                break
            page = self.events.read({"chatId": "filehelper", "fromSelf": 1, "afterSeq": head,
                                     "wait": min(50.0, remaining)})
            head = page.get("nextSeq", head)
            if not page.get("data"):
                break  # nothing new before the deadline
        result["waitedMs"] = int((time.monotonic() - started) * 1000)
        return result

    def unreplied_ext(self, query: dict) -> dict:
        min_hours = bounded_float(query.get("minHours"), 2.0, 0.0, 1440.0)
        max_days = bounded_float(query.get("maxDays"), 14.0, 0.01, 90.0)
        if min_hours * 3600 >= max_days * 86400:
            raise ValueError("minHours must be shorter than maxDays")
        payload = {
            "minHours": min_hours, "maxDays": max_days,
            "includeGroups": query_flag(query.get("includeGroups"), True),
            "limit": bounded_int(query.get("limit"), 100, 1, 500),
            "includeTransfers": query_flag(query.get("includeTransfers"), True),
            "includeAtAll": query_flag(query.get("includeAtAll"), True),
        }
        if query.get("budgetSeconds") not in (None, ""):
            payload["budgetSeconds"] = bounded_int(query.get("budgetSeconds"), 60, 1, 120)
        self._require_connected()
        return self._worker("agentx_unreplied_ext", payload, timeout=150)

    def history_ext(self, payload: dict) -> dict:
        self._require_connected()
        return self._worker("agentx_history_ext", payload, timeout=90)

    def group_nicknames(self, query: dict) -> dict:
        chat_id = agentx_exact_id(query.get("chatId"), "chatId", required=False)
        if chat_id and not chat_id.endswith("@chatroom"):
            raise ValueError("chatId must be an exact chatroom id")
        payload = {"limit": bounded_int(query.get("limit"), 500, 1, 5000)}
        if chat_id:
            payload["chatId"] = chat_id
        self._require_connected()
        return self._worker("agentx_group_nicknames", payload, timeout=30)

    def contacts_op(self, operation: str, params: dict):
        """GW7/GW8/GW14/GW18 (agentx_contacts); params validated in-process first."""
        module = agentx_module("agentx_contacts")
        payload = module.normalize(operation, params)
        self._require_connected()
        return self._worker(operation, payload, timeout=module.TIMEOUTS[operation])

    def search_v2(self, query: dict) -> dict:
        """GET /v1/search (GW15): in-process FTS index; legacy scan while it builds."""
        if query_flag(query.get("forceLegacy"), False) or self.search_indexer is None:
            result = self.search(
                query.get("q"), query.get("sender"), query.get("chatId"),
                int(query["after"]) if query.get("after") else None,
                int(query["before"]) if query.get("before") else None,
                bounded_int(query.get("limit"), 50, 1, 200),
            )
            if isinstance(result, dict):
                result.setdefault("engine", "legacy-bridge")
            return result
        module = agentx_module("agentx_search")
        payload = {k: v for k, v in query.items() if k != "forceLegacy"}
        try:
            exclude = agentx_module("agentx_events")._outbound_hashes("filehelper", RUNTIME_HOME)
        except Exception:
            LOG.exception("gateway send ledger unreadable for search exclusion")
            exclude = None
        try:
            result = module.query(dict(payload), self.search_indexer.path, exclude_sent=exclude)
        except sqlite3.DatabaseError as exc:  # index being rebuilt / locked
            LOG.warning("search index query failed: %s", exc)
            result = None
        if result is None:
            # index not ready: worker legacy scan (needs the profile)
            self._require_connected()
            result = self._worker("agentx_search", payload, timeout=110)
        return self._exclude_gateway_sends(result)

    def _exclude_gateway_sends(self, result):
        """GW15: the assistant's own filehelper pushes never appear as hits."""
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            return result
        def candidate(item):
            return (isinstance(item, dict) and item.get("chatId") == "filehelper"
                    and item.get("fromSelf") and isinstance(item.get("content"), str)
                    and not item.get("contentTruncated"))
        if not any(candidate(item) for item in result["data"]):
            result.setdefault("gatewaySentExcluded", 0)
            return result
        sent = self.archive.filehelper_sent_hashes()
        kept, excluded = [], 0
        for item in result["data"]:
            if candidate(item):
                try:
                    digest = text_sha256(item["content"])
                except ValueError:
                    digest = None
                if digest in sent:
                    excluded += 1
                    continue
            kept.append(item)
        result["data"] = kept
        result["count"] = len(kept)
        # the index query already drops pushes (exclude_sent); this net only
        # catches the legacy scan, so keep totals consistent with what it drops
        result["gatewaySentExcluded"] = int(result.get("gatewaySentExcluded") or 0) + excluded
        if excluded and isinstance(result.get("totalMatches"), int):
            result["totalMatches"] = max(len(kept), result["totalMatches"] - excluded)
        return result

    def remark_capabilities(self, query: dict, role: str | None) -> tuple[int, dict]:
        live = query_flag(query.get("live"), False)
        username = agentx_exact_id(query.get("username"), "username", required=live)
        payload: dict = {"live": live}
        if username:
            payload["username"] = username
        if query.get("allowMarkRead") not in (None, ""):
            payload["allowMarkRead"] = query_flag(query.get("allowMarkRead"), False)
        if not live:
            self._require_connected()
            return 200, self._worker("agentx_remark_caps", payload, timeout=30)
        # live=1 opens the contact's 设置备注和标签 dialog (types probe values, cancels)
        if role != "full":
            return 403, {"error": "live=1 touches the Weixin UI; the full key is required"}
        admin = self.admin
        if admin is None:
            return 503, {"error": "write admission control is unavailable"}
        paused = admin.writes_state()
        if paused.get("paused"):
            return 423, {"error": "writes are paused", "writesPaused": True,
                         "reason": paused.get("reason")}
        if not self.allow_legacy_ui_writes or self.phase != "connected":
            return 503, {"error": "native Weixin UI session is unavailable", "dispatchAttempted": False}
        with self.agentx_lock:
            self.agentx_in_progress.set()
            try:
                with self.worker_priority("ui"):
                    return 200, self._worker("agentx_remark_caps", payload, timeout=AGENTX_UI_TIMEOUT)
            finally:
                self.agentx_in_progress.clear()

    def search(self, query: str | None, sender: str | None, chat_id: str | None,
               after: int | None, before: int | None, limit: int):
        """Keyword/sender search over every local chat in a time window."""
        self._require_connected()
        return self._worker("search", {
            "query": query, "sender": sender, "chatId": chat_id,
            "after": after, "before": before, "limit": limit,
        }, timeout=110)

    def media(self, chat_id: str, limit: int, cursor: str | None = None):
        self._require_connected()
        return self._worker("media", {"chatId": chat_id, "limit": limit, "cursor": cursor})

    def recent(self, chat_id: str | None, query: str | None, limit: int):
        self._require_connected()
        return self._worker("recent", {"chatId": chat_id, "query": query, "limit": limit})

    def message_changes(self, chat_id: str, after_seq: str | int | None, limit: int):
        """Read one chat incrementally using its profile sort_seq cursor."""
        self._require_connected()
        return self._worker(
            "message_changes",
            {"chatId": chat_id, "afterSeq": after_seq, "limit": limit},
        )

    def attachments(self, chat_id: str, after_seq: str | int | None, limit: int):
        """Read bounded attachment metadata; payload bytes never leave the bridge."""
        self._require_connected()
        return self._worker(
            "attachments",
            {"chatId": chat_id, "afterSeq": after_seq, "limit": limit},
        )

    def fetch_file(self, chat_id: str, local_id: int, shard: int | None = None) -> dict:
        """Return one received, md5/size-verified file from msg/file (read-only)."""
        chat_id = str(chat_id or "").strip()
        if not FILE_CHAT_ID_RE.fullmatch(chat_id) or ".." in chat_id:
            raise ValueError("chatId must be an exact Weixin chat id")
        if int(local_id) < 1:
            raise ValueError("localId must be a positive integer")
        self._require_connected()
        payload = {"chatId": chat_id, "localId": int(local_id)}
        if shard is not None:
            payload["shard"] = int(shard)
        found = self._worker("file_lookup", payload, timeout=60)
        if not isinstance(found, dict):
            raise RuntimeError("Bridge returned an invalid file lookup")
        public = {key: found.get(key) for key in FILE_PUBLIC_KEYS if found.get(key) is not None}
        if not found.get("found"):
            return {
                "found": False,
                "status": int(found.get("status") or 404),
                "reason": str(found.get("reason") or "not_found"),
                "error": str(found.get("message") or "File not available"),
                **public,
            }
        try:
            data, md5, sha256 = read_verified_message_file(found, FILE_FETCH_MAX_BYTES)
        except FileFetchError as exc:
            return {"found": False, "status": exc.status, "reason": exc.reason, "error": str(exc), **public}
        return {
            "found": True,
            "data": data,
            "md5": md5,
            "sha256": sha256,
            "fileName": str(found.get("fileName") or "download"),
            "storedName": str(found.get("storedName") or ""),
            "matchedBy": str(found.get("matchedBy") or ""),
        }

    def fetch_media(self, chat_id: str, local_id: int, shard: int | None = None) -> dict:
        """Return one received image/voice/video (decrypted) once; the temp copy is removed."""
        chat_id = str(chat_id or "").strip()
        if not FILE_CHAT_ID_RE.fullmatch(chat_id) or ".." in chat_id:
            raise ValueError("chatId must be an exact Weixin chat id")
        if int(local_id) < 1:
            raise ValueError("localId must be a positive integer")
        self._require_connected()
        payload = {"chatId": chat_id, "localId": int(local_id)}
        if shard is not None:
            payload["shard"] = int(shard)
        found = self._worker("media_fetch", payload, timeout=120)
        if not isinstance(found, dict):
            raise RuntimeError("Bridge returned an invalid media lookup")
        if not found.get("found"):
            return {"found": False, "status": int(found.get("status") or 404),
                    "reason": str(found.get("reason") or "not_found"),
                    **{k: found.get(k) for k in ("chatId", "localId", "kind", "localType", "shard", "candidateShards")
                       if found.get(k) is not None}}
        root = os.path.realpath(MEDIA_FETCH_DIR)
        path = os.path.realpath(str(found.get("path") or ""))
        try:
            inside = os.path.commonpath([os.path.normcase(path), os.path.normcase(root)]) == os.path.normcase(root)
        except ValueError:
            inside = False
        if not inside or path == root or not os.path.isfile(path):
            return {"found": False, "status": 403, "reason": "outside_media_store"}
        try:
            if os.path.getsize(path) > MEDIA_FETCH_MAX_BYTES:
                return {"found": False, "status": 413, "reason": "too_large"}
            with open(path, "rb") as handle:
                data = handle.read(MEDIA_FETCH_MAX_BYTES + 1)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
        if md5 != str(found.get("md5") or ""):
            return {"found": False, "status": 409, "reason": "file_changed"}
        return {"found": True, "data": data, "md5": md5, "sha256": hashlib.sha256(data).hexdigest(),
                "fileName": str(found.get("fileName") or "media"), "storedName": str(found.get("fileName") or ""),
                "matchedBy": "media:" + str(found.get("kind")), "kind": str(found.get("kind")),
                "thumbnail": bool(found.get("thumbnail"))}

    def chats(self, limit: int, include_counts: bool = False):
        self._require_connected()
        return self._worker(
            "chats", {"limit": limit, "includeCounts": bool(include_counts)}
        )

    def groups(self, limit: int, include_members: bool = False):
        self._require_connected()
        return self._worker(
            "groups", {"limit": limit, "includeMembers": bool(include_members)}
        )

    def group_members(self, group_id: str):
        self._require_connected()
        return self._worker("group_members", {"groupId": group_id})

    def outbound_status(self, idempotency_key: str):
        if not re.fullmatch(r"[A-Za-z0-9._:-]{16,200}", idempotency_key or ""):
            raise ValueError("A 16 to 200 character idempotency key is required")
        return self.archive.get_send(idempotency_key)

    def _run_send(self, receiver: str, text: str, idempotency_key: str):
        with self.send_lock:
            self.send_in_progress.set()
            stage = "connection_preflight"
            try:
                if not self.allow_legacy_ui_writes:
                    raise BridgeWorkerError(
                        "Legacy UI send is disabled; protocol860 background backend is required",
                        details={
                            "stage": "backend_gate",
                            "dispatchAttempted": False,
                            "backend": "protocol860_hybrid",
                            "usesUiAutomation": False,
                        },
                    )
                self._require_connected()
                if self.phase != "connected":
                    raise RuntimeError(
                        "Native Weixin UI session is unavailable; profile reads remain available"
                    )
                stage = "bridge_worker"
                # send_lock is held: one send at a time owns this timestamp
                self._send_started_at = int(time.time()) - 5
                with self.worker_priority("send"):
                    result = self._worker(
                        "send_text",
                        {
                            "receiver": receiver,
                            "text": text,
                            "textSha256": text_sha256(text),
                        },
                        timeout=75,
                    )
                worker_digest = str(
                    result.get("inputSha256") or result.get("textSha256") or ""
                ).casefold()
                if worker_digest != text_sha256(text):
                    raise BridgeWorkerError(
                        "Worker UTF-8 hash differs from the API request",
                        details={
                            "stage": "worker_encoding_gate",
                            # The worker may already have dispatched the message.
                            "dispatchAttempted": True,
                            "expectedSha256": text_sha256(text),
                            "workerSha256": worker_digest,
                        },
                    )
                if not result.get("verified") and result.get("readbackError"):
                    result = self._extend_send_readback(receiver, text, result)
                if result.get("verified"):
                    completed = self.archive.update_send(
                        idempotency_key, "verified", 0, result
                    )
                    if getattr(self, "events", None) is not None:
                        self.events.trigger()
                    return {"replayed": False, **completed, "verification": result}
                completed = self.archive.update_send(
                    idempotency_key, "indeterminate", 2, result
                )
                return {"replayed": False, **completed, "verification": result}
            except BridgeWorkerError as exc:
                attempted = exc.details.get("dispatchAttempted")
                status = "failed_retryable" if attempted is False else "indeterminate"
                code = 1 if status == "failed_retryable" else 2
                completed = self.archive.update_send(
                    idempotency_key,
                    status,
                    code,
                    {"error": str(exc), "bridge": exc.details},
                )
                return {"replayed": False, **completed, "error": str(exc)}
            except Exception as exc:
                status = "failed_retryable" if stage == "connection_preflight" else "indeterminate"
                code = 1 if status == "failed_retryable" else 2
                completed = self.archive.update_send(
                    idempotency_key,
                    status,
                    code,
                    {"error": f"{type(exc).__name__}: {exc}", "stage": stage},
                )
                LOG.exception("Unexpected send failure")
                return {"replayed": False, **completed, "error": str(exc)}
            finally:
                self.send_in_progress.clear()

    def _extend_send_readback(self, receiver: str, text: str, result: dict) -> dict:
        """GW9: the bridge waits ~8 s for its readback; look ~7 s more by hash."""
        seconds = bounded_int(self.config.get("sendReadbackExtraSeconds"), 7, 0, 15)
        if seconds <= 0:
            return result
        try:
            with self.worker_priority("send"):
                found = self._worker("agentx_send_readback", {
                    "chatId": receiver, "textSha256": text_sha256(text),
                    "sinceTime": int(getattr(self, "_send_started_at", 0) or time.time() - 90),
                    "timeoutSec": seconds,
                }, timeout=60)
        except Exception as exc:
            result = dict(result)
            result["extendedReadback"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
            return result
        result = dict(result)
        result["extendedReadback"] = found
        if isinstance(found, dict) and found.get("verified"):
            result["verified"] = True
            result["verifiedBy"] = "agentx_send_readback"
            result["readback"] = {
                "sort_seq": found.get("seq"), "local_id": found.get("localId"),
                "server_id": found.get("serverId"), "timestamp": found.get("messageTime"),
                "messageShard": found.get("messageShard"),
            }
        return result

    def send_text(
        self,
        receiver: str,
        text: str,
        idempotency_key: str,
        *,
        expected_sha256: str | None = None,
        respond_async: bool = False,
        raw_text: bool = False,
    ):
        if not re.fullmatch(r"[A-Za-z0-9_@.:-]{3,160}", receiver):
            raise ValueError("Receiver must be one exact wxid or chatroom id")
        text, text_bytes = canonical_text_bytes(text)
        if not text or len(text) > 5000:
            raise ValueError("Text must contain 1 to 5000 characters")
        digest = hashlib.sha256(text_bytes).hexdigest()
        if not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256 or ""):
            raise ValueError("X-Text-SHA256 is required for UTF-8 write verification")
        if not secrets.compare_digest(digest, str(expected_sha256).casefold()):
            raise ValueError("X-Text-SHA256 does not match the received UTF-8 text")
        if not re.fullmatch(r"[A-Za-z0-9._:-]{16,200}", idempotency_key or ""):
            raise ValueError("A 16 to 200 character idempotency key is required")
        # msgtext-newline-guard: X-Text-SHA256 is checked against the text the
        # client sent (above); from here on the gateway sends, stores and reads
        # back the corrected text.
        fixed_text, newline_fixes = msgtext_fix(text, raw_text)
        if newline_fixes:
            text, text_bytes = canonical_text_bytes(fixed_text)
            LOG.info("msgtext: restored %d literal \\n in a send body", newline_fixes)
        extra = {"newlinesRestored": newline_fixes} if newline_fixes else {}
        prior, should_send = self.archive.begin_send(idempotency_key, receiver, text)
        if not should_send:
            return {"replayed": True, **prior, **extra}
        if respond_async:
            thread = threading.Thread(
                target=self._run_send,
                args=(receiver, text, idempotency_key),
                name=f"WeChatSend-{idempotency_key[-12:]}",
                daemon=True,
            )
            try:
                thread.start()
            except Exception as exc:
                failed = self.archive.update_send(
                    idempotency_key,
                    "failed_retryable",
                    1,
                    {"error": f"{type(exc).__name__}: {exc}", "stage": "thread_start"},
                )
                return {"replayed": False, **failed, "error": str(exc), **extra}
            return {"replayed": False, "accepted": True, **prior, **extra}
        result = self._run_send(receiver, text, idempotency_key)
        if extra and isinstance(result, dict):
            result = {**result, **extra}
        return result

    def _run_send_file(
        self,
        receiver: str,
        file_name: str,
        raw_bytes: bytes,
        file_sha256: str,
        idempotency_key: str,
    ):
        stage_dir = None
        keep_staged = False
        _sweep_stale_api_uploads()
        with self.send_lock:
            self.send_in_progress.set()
            stage = "connection_preflight"
            try:
                if not self.allow_legacy_ui_writes:
                    raise BridgeWorkerError(
                        "Legacy UI send is disabled; protocol860 background backend is required",
                        details={
                            "stage": "backend_gate",
                            "dispatchAttempted": False,
                            "backend": "protocol860_hybrid",
                            "usesUiAutomation": False,
                        },
                    )
                self._require_connected()
                if self.phase != "connected":
                    raise RuntimeError(
                        "Native Weixin UI session is unavailable; profile reads remain available"
                    )
                expected_wxid = (
                    str(self.config.get("ownerWxid") or "").strip()
                    or str(self.account or "").strip()
                )
                if not expected_wxid:
                    raise BridgeWorkerError(
                        "Signed-in Weixin account wxid is not yet known",
                        details={"stage": "account_gate", "dispatchAttempted": False},
                    )
                stage = "stage_upload"
                stage_dir = FILE_SEND_ROOT / "api" / uuid.uuid4().hex
                stage_dir.mkdir(parents=True, exist_ok=True)
                staged_path = (stage_dir / file_name).resolve()
                staged_path.write_bytes(raw_bytes)
                stage = "bridge_worker"
                self._send_started_at = int(time.time()) - 5
                strict_build = bool(self.config.get("strictFileBuildAllowlist"))
                with self.worker_priority("send"):
                    result = self._worker(
                        "send_file",
                        {
                            "receiver": receiver,
                            "path": str(staged_path),
                            "fileName": file_name,
                            "sha256": file_sha256,
                            "expectedWxid": expected_wxid,
                            "allowImages": True,
                            "allowWeixin4": not strict_build,
                        },
                        timeout=120,
                    )
                if result.get("verified"):
                    completed = self.archive.update_send(
                        idempotency_key, "verified", 0, result
                    )
                    if getattr(self, "events", None) is not None:
                        self.events.trigger()
                    return {"replayed": False, **completed, "verification": result}
                keep_staged = True
                completed = self.archive.update_send(
                    idempotency_key, "indeterminate", 2, result
                )
                return {"replayed": False, **completed, "verification": result}
            except BridgeWorkerError as exc:
                attempted = exc.details.get("dispatchAttempted")
                status = "failed_retryable" if attempted is False else "indeterminate"
                keep_staged = status == "indeterminate"
                code = 1 if status == "failed_retryable" else 2
                completed = self.archive.update_send(
                    idempotency_key,
                    status,
                    code,
                    {"error": str(exc), "bridge": exc.details},
                )
                return {"replayed": False, **completed, "error": str(exc)}
            except Exception as exc:
                status = (
                    "failed_retryable"
                    if stage in ("connection_preflight", "stage_upload")
                    else "indeterminate"
                )
                keep_staged = status == "indeterminate"
                code = 1 if status == "failed_retryable" else 2
                completed = self.archive.update_send(
                    idempotency_key,
                    status,
                    code,
                    {"error": f"{type(exc).__name__}: {exc}", "stage": stage},
                )
                LOG.exception("Unexpected file send failure")
                return {"replayed": False, **completed, "error": str(exc)}
            finally:
                if stage_dir is not None and not keep_staged:
                    try:
                        shutil.rmtree(stage_dir, ignore_errors=True)
                    except Exception:
                        pass
                self.send_in_progress.clear()

    def send_file(
        self,
        receiver: str,
        file_name: str,
        content_base64: str,
        idempotency_key: str,
        *,
        expected_sha256: str | None = None,
        image_only: bool = False,
        respond_async: bool = False,
    ):
        name, raw_bytes, file_sha256, request_digest = validate_file_send_inputs(
            receiver,
            file_name,
            content_base64,
            idempotency_key,
            expected_sha256,
            image_only=image_only,
        )
        prior, should_send = self.archive.begin_send_digest(
            idempotency_key, receiver, request_digest
        )
        if not should_send:
            return {"replayed": True, **prior}
        if respond_async:
            thread = threading.Thread(
                target=self._run_send_file,
                args=(receiver, name, raw_bytes, file_sha256, idempotency_key),
                name=f"WeChatFileSend-{idempotency_key[-12:]}",
                daemon=True,
            )
            try:
                thread.start()
            except Exception as exc:
                failed = self.archive.update_send(
                    idempotency_key,
                    "failed_retryable",
                    1,
                    {"error": f"{type(exc).__name__}: {exc}", "stage": "thread_start"},
                )
                return {"replayed": False, **failed, "error": str(exc)}
            return {"replayed": False, "accepted": True, **prior}
        return self._run_send_file(receiver, name, raw_bytes, file_sha256, idempotency_key)

    def _run_group_create(self, members: list[dict], idempotency_key: str):
        with self.group_lock:
            self.group_in_progress.set()
            try:
                if not self.allow_legacy_ui_writes:
                    raise BridgeWorkerError(
                        "Native UI writes are disabled (allowLegacyUiWrites=false)",
                        details={"stage": "backend_gate", "dispatchAttempted": False},
                    )
                self._require_connected()
                with self.worker_priority("ui"):
                    result = self._worker(
                        "create_group", {"members": members}, timeout=90
                    )
                if result.get("verified"):
                    completed = self.archive.update_group(
                        idempotency_key, "verified", 0, result
                    )
                    return {"replayed": False, **completed, "verification": result}
                completed = self.archive.update_group(
                    idempotency_key, "indeterminate", 2, result
                )
                return {"replayed": False, **completed, "verification": result}
            except BridgeWorkerError as exc:
                attempted = exc.details.get("dispatchAttempted")
                status = "failed_retryable" if attempted is False else "indeterminate"
                code = 1 if status == "failed_retryable" else 2
                completed = self.archive.update_group(
                    idempotency_key,
                    status,
                    code,
                    {"error": str(exc), "bridge": exc.details},
                )
                return {"replayed": False, **completed, "error": str(exc)}
            except Exception as exc:
                status = "failed_retryable"
                code = 1
                completed = self.archive.update_group(
                    idempotency_key,
                    status,
                    code,
                    {"error": f"{type(exc).__name__}: {exc}", "stage": "connection_preflight"},
                )
                LOG.exception("Unexpected group creation failure")
                return {"replayed": False, **completed, "error": str(exc)}
            finally:
                self.group_in_progress.clear()

    def create_group(self, members: list[dict], idempotency_key: str, confirmation: str):
        if confirmation != "EXECUTE":
            raise ValueError("Group creation requires confirmation='EXECUTE'")
        if not isinstance(members, list) or not 1 <= len(members) <= 40:
            raise ValueError("members must contain 1 to 40 entries")
        normalized = []
        seen = set()
        for item in members:
            if not isinstance(item, dict):
                raise ValueError("Each group member must be an object")
            username = str(item.get("username") or item.get("userId") or "").strip()
            query = str(item.get("query") or "").strip()
            expected_name = str(item.get("expectedName") or item.get("name") or "").strip()
            if not username or not query or not expected_name:
                raise ValueError("Each group member requires username, query and expectedName")
            if username in seen:
                raise ValueError(f"Duplicate group member username: {username}")
            seen.add(username)
            normalized.append({
                "username": username,
                "query": query,
                "expectedName": expected_name,
            })
        if not re.fullmatch(r"[A-Za-z0-9._:-]{16,200}", idempotency_key or ""):
            raise ValueError("A 16 to 200 character idempotency key is required")
        prior, should_create = self.archive.begin_group(idempotency_key, normalized)
        if not should_create:
            return {"replayed": True, **prior, "verification": prior.get("detail")}
        return self._run_group_create(normalized, idempotency_key)

    def group_status(self, idempotency_key: str):
        if not re.fullmatch(r"[A-Za-z0-9._:-]{16,200}", idempotency_key or ""):
            raise ValueError("A 16 to 200 character idempotency key is required")
        return self.archive.get_group(idempotency_key)


def load_or_create_config() -> tuple[dict, str]:
    if CONFIG_PATH.exists():
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    else:
        config = {
            "bind": "127.0.0.1",
            "port": 3211,
            "rpcPort": 10086,
            "keepWeixinRunning": True,
            "monitorIntervalSeconds": 15,
            "weixinExecutable": str(DEFAULT_WEIXIN_EXE),
        }
        CONFIG_PATH.write_text(json.dumps(config, indent=2), encoding="utf-8")
    config.setdefault("keepWeixinRunning", True)
    config.setdefault("monitorIntervalSeconds", 15)
    config.setdefault("weixinExecutable", str(DEFAULT_WEIXIN_EXE))
    if config.get("bind") != "127.0.0.1":
        raise ValueError("Gateway bind address must remain 127.0.0.1")
    if not isinstance(config.get("keepWeixinRunning"), bool):
        raise ValueError("keepWeixinRunning must be a boolean")
    if not isinstance(config.get("allowLegacyUiWrites", False), bool):
        raise ValueError("allowLegacyUiWrites must be JSON true or false, without quotes")
    bounded_int(config.get("monitorIntervalSeconds"), 15, 10, 300)
    if Path(str(config.get("weixinExecutable"))).resolve() != DEFAULT_WEIXIN_EXE.resolve():
        raise ValueError("weixinExecutable must remain the installed Weixin path")
    if API_KEY_PATH.exists():
        api_key = API_KEY_PATH.read_text(encoding="utf-8").strip()
    else:
        api_key = secrets.token_urlsafe(48)
        API_KEY_PATH.write_text(api_key + "\n", encoding="utf-8")
    if len(api_key) < 32:
        raise ValueError("Gateway API key is invalid")
    # A separate read-only credential lets a remote Agent inspect the profile
    # without gaining text-send/group-creation authority.  It is generated once
    # beside the full key and is never returned by any endpoint or log.
    if READ_API_KEY_PATH.exists():
        read_api_key = READ_API_KEY_PATH.read_text(encoding="utf-8").strip()
    else:
        read_api_key = secrets.token_urlsafe(48)
        READ_API_KEY_PATH.write_text(read_api_key + "\n", encoding="utf-8")
    if len(read_api_key) < 32:
        raise ValueError("Gateway read-only API key is invalid")
    return config, api_key


INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>微信自动化网关</title><style>
:root{color-scheme:dark;font-family:system-ui,"Microsoft YaHei",sans-serif}body{margin:0;background:#111b21;color:#e9edef}main{max-width:760px;margin:auto;padding:32px 18px}h1{margin:0 0 8px}.sub{color:#aebac1}.card{margin-top:20px;padding:22px;border:1px solid #2a3942;border-radius:16px;background:#202c33}.state{font-size:20px;font-weight:700}.dot{display:inline-block;width:11px;height:11px;border-radius:50%;background:#f0b429;margin-right:9px}.connected .dot{background:#07c160}.error .dot{background:#f15c6d}#qr{display:none;width:min(360px,100%);background:#fff;border-radius:10px;margin:22px auto}#refresh{display:none;margin:12px auto 0;padding:9px 15px;border:1px solid #8696a0;border-radius:8px;background:#2a3942;color:#e9edef;cursor:pointer}#refresh:disabled{opacity:.55;cursor:wait}li{margin:9px 0}code{background:#111b21;padding:2px 7px;border-radius:5px}</style></head>
<body><main><h1>微信自动化网关</h1><p class="sub">直接读取本机 xwechat_files profile，并支持经确认后发送消息。</p>
  <section class="card"><div id="state" class="state"><span class="dot"></span><span>正在启动…</span></div><p id="hint">正在检查微信 4.x profile。</p><button id="refresh" type="button">打开新版微信</button></section>
<section class="card"><strong>扫码步骤</strong><ol><li>二维码显示在桌面“微信”原生窗口。</li><li>手机微信扫一扫并确认登录。</li><li>首次同步生成 xwechat_files 后，此页显示“已连接”。</li><li>读取联系人、会话和历史，再启用经确认的发送工具。</li></ol></section>
<script>
const state=document.querySelector('#state'),qr=document.querySelector('#qr'),hint=document.querySelector('#hint'),refresh=document.querySelector('#refresh');
async function tick(){try{const s=await fetch('/v1/status',{cache:'no-store'}).then(r=>r.json());state.className='state '+(s.connection==='connected'?'connected':s.connection==='error'?'error':'');state.lastChild.textContent={connected:'Profile 已连接',awaiting_scan:'等待原生微信扫码',launching_wechat:'正在打开微信',starting:'正在启动',error:'启动失败'}[s.connection]||s.connection;refresh.style.display=s.connection==='connected'?'none':'block';hint.textContent=s.connection==='connected'?'本机 profile 读写网关已就绪。':(s.lastError||'请在桌面微信窗口扫码并在手机确认。');}catch(e){state.className='state error';state.lastChild.textContent='网关未响应';hint.textContent=String(e)}}
refresh.addEventListener('click',async()=>{refresh.disabled=true;hint.textContent='正在打开新版微信…';try{const r=await fetch('/v1/qr/refresh',{method:'POST'});if(!r.ok)throw new Error((await r.json()).error||('HTTP '+r.status));await tick()}catch(e){hint.textContent='打开失败：'+String(e)}finally{refresh.disabled=false}});
tick();setInterval(tick,2500);
</script></main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "WeChatLocalGateway/1.0"

    @property
    def app(self) -> GatewayState:
        return self.server.app

    @property
    def api_key(self) -> str:
        return self.server.api_key

    def log_message(self, fmt, *args):
        LOG.info("HTTP %s - %s", self.address_string(), fmt % args)

    def _json(self, status: int, payload, extra_headers: dict | None = None):
        body = json.dumps(json_safe(payload), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, status: int, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, result: dict):
        body = result["data"]
        self.send_response(200)
        self.send_header("Content-Type", file_content_type(result["fileName"]))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", content_disposition(result["fileName"]))
        self.send_header("X-File-Sha256", result["sha256"])
        self.send_header("X-File-Md5", result["md5"])
        self.send_header("X-File-Matched-By", result["matchedBy"])
        self.send_header("X-File-Stored-Name", quote(result["storedName"], safe=""))
        if "thumbnail" in result:
            # Media fetch falls back to the thumbnail when the original was never
            # downloaded in Weixin; say so instead of passing it off as the image.
            self.send_header("X-Media-Variant", "thumbnail" if result["thumbnail"] else "original")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _auth_role(self) -> str | None:
        supplied = self.headers.get("X-API-Key", "")
        bearer = self.headers.get("Authorization", "")
        if bearer.startswith("Bearer "):
            supplied = bearer[7:]
        if secrets.compare_digest(supplied, self.api_key):
            return "full"
        read_key = getattr(self.server, "read_api_key", "")
        if read_key and secrets.compare_digest(supplied, read_key):
            return "read"
        return None

    def _require_auth(self, *, write: bool = False):
        role = self._auth_role()
        if role is None:
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "Local API key required"})
            return False
        if write and role != "full":
            self._json(HTTPStatus.FORBIDDEN, {"error": "Read-only API key cannot perform writes"})
            return False
        self.auth_role = role
        return True

    def _drain_body(self, max_bytes: int = 1_000_000):
        raw_len = self.headers.get("Content-Length")
        try:
            parsed_len = int(raw_len) if raw_len is not None else 0
        except ValueError:
            self.close_connection = True
            return
        if parsed_len > max_bytes or parsed_len < 0:
            self.close_connection = True
            return
        if parsed_len:
            self.rfile.read(parsed_len)

    def _body(self, max_bytes: int = 1_000_000):
        raw_len = self.headers.get("Content-Length")
        if raw_len is not None:
            try:
                parsed_len = int(raw_len)
            except ValueError as exc:
                self.close_connection = True
                raise ValueError("Invalid Content-Length header") from exc
            if parsed_len < 0:
                self.close_connection = True
                raise ValueError("Invalid Content-Length header")
            if parsed_len > max_bytes:
                raise PayloadTooLargeError(f"Request body exceeds {max_bytes} byte limit")
            length = parsed_len
        else:
            length = 0
        raw = self.rfile.read(length)
        try:
            decoded = (raw or b"{}").decode("utf-8", "strict")
            value = json.loads(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Request body must be strict UTF-8 JSON") from exc
        if not isinstance(value, dict):
            raise ValueError("Request body must be a JSON object")
        return value

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
            if parsed.path == "/":
                return self._bytes(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
            if parsed.path in ("/health", "/v1/status"):
                return self._json(200, self.app.status())
            if parsed.path == "/v1/qr.png":
                return self._bytes(200, self.app.qr_png(), "image/png")
            if not self._require_auth():
                return
            routed = self._wave2_get(parsed.path, query)
            if routed is not None:
                return self._json(*routed)
            if parsed.path == "/v1/capabilities":
                return self._json(200, self.app.capabilities(getattr(self, "auth_role", None)))
            if parsed.path == "/v1/self":
                return self._json(200, self.app.self_info())
            if parsed.path == "/v1/contacts":
                rows = self.app.contacts(query.get("q"), bounded_int(query.get("limit"), 100, 1, 5000))
                return self._json(200, {"data": rows, "count": len(rows)})
            if parsed.path == "/v1/databases":
                rows = self.app.databases()
                return self._json(200, {"data": rows, "count": len(rows)})
            if parsed.path == "/v1/outbound":
                return self._json(200, self.app.outbound_status(str(query.get("key") or "")))
            if parsed.path == "/v1/groups/status":
                return self._json(200, self.app.group_status(str(query.get("key") or "")))
            if parsed.path == "/v1/chats":
                include_counts = str(query.get("includeCounts") or "").casefold() in {
                    "1", "true", "yes",
                }
                rows = self.app.chats(
                    bounded_int(query.get("limit"), 100, 1, 1000), include_counts
                )
                return self._json(200, {
                    "data": rows,
                    "count": len(rows),
                    "coverage": "local-profile",
                    "messageCounts": "computed" if include_counts else "skipped",
                })
            if parsed.path == "/v1/groups":
                include_members = str(query.get("includeMembers") or "").casefold() in {
                    "1", "true", "yes",
                }
                rows = self.app.groups(
                    bounded_int(query.get("limit"), 100, 1, 1000), include_members
                )
                return self._json(200, {
                    "data": rows,
                    "count": len(rows),
                    "coverage": "local-profile-best-effort",
                    "membersIncluded": include_members,
                })
            if parsed.path == "/v1/groups/members":
                snapshot = self.app.group_members(str(query.get("groupId") or ""))
                return self._json(200, snapshot)
            if parsed.path == "/v1/history":
                before = int(query["before"]) if query.get("before") else None
                after = int(query["after"]) if query.get("after") else None
                before_seq = query.get("beforeSeq")
                if before_seq not in (None, "") and not HISTORY_CURSOR_RE.fullmatch(before_seq):
                    raise ValueError("beforeSeq must be s:<sort_seq>[:<shard>:<local_id>] or a sort_seq")
                page = self.app.history(query.get("chatId"), query.get("q"), before, after, bounded_int(query.get("limit"), 50, 1, 200), query.get("cursor"), before_seq)
                return self._json(200, page)
            if parsed.path == "/v1/people":
                return self._json(200, self.app.people(
                    query.get("q"),
                    query.get("username"),
                    bounded_int(query.get("limit"), 20, 1, 500),
                    query_flag(query.get("friendsOnly"), False),
                    query_flag(query.get("withStats"), True),
                ))
            if parsed.path == "/v1/pins":
                return self._json(200, self.app.pins(query_flag(query.get("withStats"), True)))
            if parsed.path == "/v1/unreplied":
                return self._json(200, self.app.unreplied(
                    bounded_float(query.get("minHours"), 2.0, 0.0, 1440.0),
                    bounded_float(query.get("maxDays"), 14.0, 0.01, 90.0),
                    query_flag(query.get("includeGroups"), True),
                    bounded_int(query.get("limit"), 100, 1, 500),
                ))
            if parsed.path == "/v1/stats":
                return self._json(200, self.app.stats(query.get("chatId")))
            if parsed.path == "/v1/ops":
                return self._json(200, self.app.agentx_op_status(str(query.get("key") or "")))
            if parsed.path == "/v1/search":
                result = self.app.search(
                    query.get("q"), query.get("sender"), query.get("chatId"),
                    int(query["after"]) if query.get("after") else None,
                    int(query["before"]) if query.get("before") else None,
                    bounded_int(query.get("limit"), 50, 1, 200),
                )
                return self._json(200, result)
            if parsed.path == "/v1/media/file":
                if not str(query.get("localId") or "").strip():
                    raise ValueError("localId is required")
                result = self.app.fetch_media(
                    str(query.get("chatId") or ""),
                    bounded_int(query.get("localId"), 0, 1, 2**63 - 1),
                    optional_shard(query.get("shard")),
                )
                if not result.get("found"):
                    status = int(result.pop("status", 404))
                    result.pop("found", None)
                    return self._json(status, result)
                return self._file(result)
            if parsed.path == "/v1/media":
                chat_id = str(query.get("chatId") or "").strip()
                if not chat_id:
                    raise ValueError("chatId is required")
                page = self.app.media(chat_id, bounded_int(query.get("limit"), 50, 1, 200), query.get("cursor"))
                return self._json(200, page)
            if parsed.path == "/v1/messages/changes":
                chat_id = str(query.get("chatId") or "")
                result = self.app.message_changes(
                    chat_id,
                    query.get("afterSeq", query.get("cursor")),
                    bounded_int(query.get("limit"), 100, 1, 500),
                )
                return self._json(200, result)
            if parsed.path == "/v1/attachments":
                chat_id = str(query.get("chatId") or "")
                result = self.app.attachments(
                    chat_id,
                    query.get("afterSeq", query.get("cursor")),
                    bounded_int(query.get("limit"), 100, 1, 500),
                )
                return self._json(200, result)
            if parsed.path == "/v1/files":
                if not str(query.get("localId") or "").strip():
                    raise ValueError("localId is required")
                result = self.app.fetch_file(
                    str(query.get("chatId") or ""),
                    bounded_int(query.get("localId"), 0, 1, 2**63 - 1),
                    optional_shard(query.get("shard")),
                )
                if not result.get("found"):
                    status = int(result.pop("status", 404))
                    result.pop("found", None)
                    return self._json(status, result)
                return self._file(result)
            if parsed.path == "/v1/recent":
                rows = self.app.recent(query.get("chatId"), query.get("q"), bounded_int(query.get("limit"), 50, 1, 500))
                return self._json(200, {"data": rows, "count": len(rows), "coverage": "local-profile-live"})
            return self._json(404, {"error": "Not found"})
        except KeyError as exc:
            return self._json(404, {"error": str(exc)})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        except BridgeWorkerError as exc:
            # P1 2026-11-09: a worker-side input-validation ValueError is a bad
            # request (400), not an outage; every other worker failure
            # (TypeError, builtin conversion faults on drifted DB columns,
            # timeouts, ...) stays 503. 400s are logged so drift stays visible.
            if wave1_worker_bad_request(exc):
                LOG.warning("GET %s -> 400 from worker: %s (details=%s)", self.path.split("?", 1)[0],
                            str(exc)[:300], {k: v for k, v in exc.details.items() if k != "traceback"})
                return self._json(400, {"error": str(exc), "stage": exc.details.get("stage")})
            LOG.exception("GET failed")
            return self._json(503, {"error": f"{type(exc).__name__}: {exc}"})
        except Exception as exc:
            LOG.exception("GET failed")
            return self._json(503, {"error": f"{type(exc).__name__}: {exc}"})

    # -- wechat-agent wave 2 (2026-10-28) -----------------------------------
    CONTACT_GET_OPS = {
        "/v1/contacts/export": "agentx_contacts_export",
        "/v1/contacts/diff": "agentx_contacts_diff",
        "/v1/contacts/changes": "agentx_contacts_changes",
        "/v1/contacts/origin": "agentx_contacts_origin",
        "/v1/contacts/origins": "agentx_contacts_origins",
    }
    PEOPLE_PAGE_KEYS = ("offset", "cursor", "all", "order", "tz", "tzOffsetMinutes",
                        "withGroups", "groupsLimit", "page")
    ADMIN_PATHS = frozenset({
        "/v1/health", "/v1/admin/writes", "/v1/jobs", "/v1/jobs/control",
        "/v1/agent/heartbeat", "/v1/quota", "/v1/messages/readback",
    })

    def _wave2_get(self, path: str, query: dict):
        """Wave-2 GET routes; None for paths handled by the wave-1 code below."""
        app = self.app
        role = getattr(self, "auth_role", None)
        admin = getattr(app, "admin", None)
        if admin is not None:
            routed = admin.handle("GET", path, query, None, role, self.headers)
            if routed is not None:
                return routed
        elif path in self.ADMIN_PATHS:
            return 503, {"error": "agentx_admin is unavailable on this gateway"}, {}
        if path in SOCIAL_PATHS:
            social = getattr(app, "social", None)
            if social is None:
                return 503, {"error": "agentx_social is unavailable on this gateway"}, {}
            return social.handle_get(path, query)
        try:
            if path == "/v1/events":
                return 200, app.events_read(query), {}
            if path == "/v1/filehelper/commands":
                return 200, app.filehelper_commands(query), {}
            if path == "/v1/unreplied" and query_flag(query.get("ext"), False):
                return 200, app.unreplied_ext(query), {}
            if path == "/v1/history" and query_flag(query.get("enrich"), False):
                before_seq = query.get("beforeSeq")
                if before_seq not in (None, "") and not HISTORY_CURSOR_RE.fullmatch(before_seq):
                    raise ValueError("beforeSeq must be s:<sort_seq>[:<shard>:<local_id>] or a sort_seq")
                payload = {
                    "chatId": query.get("chatId"), "query": query.get("q"),
                    "before": int(query["before"]) if query.get("before") else None,
                    "after": int(query["after"]) if query.get("after") else None,
                    "limit": bounded_int(query.get("limit"), 50, 1, 200),
                    "cursor": query.get("cursor"),
                }
                if before_seq not in (None, ""):
                    payload["beforeSeq"] = before_seq
                return 200, app.history_ext(payload), {}
            if path == "/v1/groups/nicknames":
                return 200, app.group_nicknames(query), {}
            if path == "/v1/people" and (
                any(key in query for key in self.PEOPLE_PAGE_KEYS)
                or (str(query.get("limit") or "").isdigit() and int(query["limit"]) > 500)
            ):
                return 200, app.contacts_op("agentx_people_page", query), {}
            if path in self.CONTACT_GET_OPS:
                return 200, app.contacts_op(self.CONTACT_GET_OPS[path], query), {}
            match = CONTACT_ORIGIN_PATH_RE.fullmatch(path)
            if match:
                return 200, app.contacts_op("agentx_contacts_origin",
                                            dict(query, username=match.group(1))), {}
            if path == "/v1/search":
                return 200, app.search_v2(query), {}
            if path == "/v1/search/status":
                if app.search_indexer is None:
                    return 503, {"error": "search index module unavailable",
                                 "hookError": app.hook_errors.get("search")}, {}
                return 200, app.search_indexer.status(), {}
            if path == "/v1/contacts/remark/capabilities":
                status, payload = app.remark_capabilities(query, role)
                return status, payload, {}
            if path == "/v1/labels/managed":
                return 200, app.managed_labels.view(), {}
        except BridgeWorkerError as exc:
            return worker_error_status(exc), {"error": str(exc), "stage": exc.details.get("stage")}, {}
        return None

    def _gated_write(self, path: str, body: dict):
        """Every Weixin write: validate -> admission gate (423/429) -> handler -> ledger."""
        app = self.app
        role = getattr(self, "auth_role", None)
        admin = getattr(app, "admin", None)
        if admin is None:
            return self._json(503, {"error": "write admission control (agentx_admin) is unavailable; "
                                             "writes are refused", "status": "failed_retryable",
                                    "dispatchAttempted": False})
        key = str(self.headers.get("Idempotency-Key") or body.get("idempotencyKey") or "")
        if path in SOCIAL_PATHS:
            # explicit branch (never the groupCreate fallback below): agentx_social
            # runs the admin gate, the user-command claim and admin.complete itself.
            return self._social_write(path, body, key, role)
        if path in USER_COMMAND_PATHS and body.get("confirmation") != USER_COMMAND_CONFIRMATION:
            return self._json(400, {
                "error": f"{path} runs only on an explicit user command: "
                         f"confirmation must be {USER_COMMAND_CONFIRMATION!r}",
                "status": "rejected", "dispatchAttempted": False})
        operation = AGENTX_WRITE_PATHS.get(path)
        # Validate first: a malformed request never takes a quota/rate slot.
        if operation is not None:
            if not AGENTX_KEY_RE.fullmatch(key):
                raise ValueError("A 16 to 200 character Idempotency-Key is required")
            _, normalized = app._agentx_normalize(operation, body, direct=True)
            if app.archive.peek_agentx_conflict(key, operation, normalized):
                return self._json(409, {"error": "Idempotency key was already used for a different request",
                                        "status": "key_conflict", "idempotencyKey": key,
                                        "verified": False})
            kind, field = AGENTX_GATE[operation]
            target = normalized.get(field) if field else None
        elif path == "/v1/messages/text":
            kind = "send"
            target = str(body.get("receiver") or "").strip() or None
            if target and AGENTX_KEY_RE.fullmatch(key) and isinstance(body.get("text"), str) \
                    and app.archive.peek_send_conflict(
                        key, target,
                        # same order as send_text: canonicalize, then fix (a trailing newline must not change the result)
                        canonical_text(msgtext_fix(canonical_text(body["text"]),
                                                   msgtext_raw_requested(body, self.headers))[0])):
                raise ValueError("Idempotency key was already used for a different send")
        elif path in FILE_UPLOAD_PATHS:
            kind = "send"
            target = str(body.get("receiver") or "").strip() or None
            expected_sha = (
                self.headers.get("X-File-SHA256")
                or str(body.get("fileSha256") or body.get("sha256") or "")
            )
            file_name = str(body.get("fileName") or "")
            if target and AGENTX_KEY_RE.fullmatch(key) and file_name and re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha):
                if app.archive.peek_send_digest_conflict(key, target, file_request_digest(file_name, expected_sha)):
                    raise ValueError("Idempotency key was already used for a different send")
        else:
            kind, target = "groupCreate", None
        batch = body.get("batch")
        if batch is not None and not re.fullmatch(r"[A-Za-z0-9._:\-]{1,64}", str(batch)):
            batch = None
        blocked = admin.gate(kind, target, key, body, role=role, batch=batch)
        if blocked is not None:
            return self._json(*blocked)
        claimed = None
        if operation == "mute":
            # GW24 (fix 2026-10-28): after the kill switch / quota gate, the seq
            # must be the owner's own fresh /免打扰 command for this chat.
            refusal = app.verify_user_command(normalized, key)
            if refusal is not None:
                status, payload = refusal
                admin.complete(kind, target, key, status, dict(payload, stage="user_command"),
                               role=role, batch=batch)
                return self._json(status, payload)
            command_seq = str(body.get("userCommandSeq") or "").strip()
            ok, reason = admin.claim_command(command_seq, key, str(target))
            if not ok:
                admin.complete(kind, target, key, 403, {"verified": False, "dispatchAttempted": False,
                                                        "stage": "user_command"}, role=role, batch=batch)
                return self._json(403, {"error": reason, "status": "rejected",
                                        "blockedBy": "userCommand", "dispatchAttempted": False})
            claimed = command_seq
        status_code, result = 503, {"status": "indeterminate", "error": "handler did not finish",
                                    "dispatchAttempted": None}
        try:
            status_code, result, headers = self._dispatch_write(path, operation, body, key)
            return self._json(status_code, result, headers)
        except ValueError as exc:
            status_code, result = 400, {"status": "rejected", "error": str(exc), "dispatchAttempted": False}
            return self._json(400, {"error": str(exc)})
        finally:
            try:
                admin.complete(kind, target, key, status_code, result, role=role, batch=batch)
            except Exception:
                LOG.exception("admin.complete failed for %s", path)
            if claimed is not None:
                try:
                    res = result if isinstance(result, dict) else {}
                    used = bool(res.get("verified")) or res.get("dispatchAttempted") is not False
                    admin.finish_command(claimed, key, used=used)
                except Exception:
                    LOG.exception("command claim bookkeeping failed")

    def _social_write(self, path: str, body: dict, key: str, role):
        social = getattr(self.app, "social", None)
        if social is None:
            return self._json(503, {"error": "agentx_social is unavailable; friend requests and group "
                                             "invites are refused", "status": "failed_retryable",
                                    "dispatchAttempted": False,
                                    "hookError": getattr(self.app, "hook_errors", {}).get("social")})
        status, payload, headers = social.handle_post(path, body, key, role)
        return self._json(status, payload, headers)

    def _dispatch_write(self, path: str, operation: str | None, body: dict, key: str):
        if operation is not None:
            status_code, result = self.app.agentx_write(operation, body, key)
            return status_code, result, None
        if path == "/v1/messages/text":
            respond_async = "respond-async" in self.headers.get("Prefer", "").casefold()
            result = self.app.send_text(
                str(body.get("receiver", "")),
                str(body.get("text", "")),
                key,
                expected_sha256=self.headers.get("X-Text-SHA256")
                or str(body.get("textSha256") or ""),
                respond_async=respond_async,
                raw_text=msgtext_raw_requested(body, self.headers),
            )
            try:
                result.update(agentx_module("agentx_admin").send_result_fields(result))
            except Exception:
                LOG.exception("send_result_fields failed")
            status = str(result.get("status") or "")
            if status == "failed_retryable":
                return 503, result, None
            if status == "pending":
                headers = None
                if respond_async:
                    headers = {
                        "Preference-Applied": "respond-async",
                        "Location": f"/v1/outbound?key={key}",
                    }
                return 202, result, headers
            return 200, result, None
        if path in FILE_UPLOAD_PATHS:
            respond_async = "respond-async" in self.headers.get("Prefer", "").casefold()
            expected_sha = (
                self.headers.get("X-File-SHA256")
                or str(body.get("fileSha256") or body.get("sha256") or "")
            )
            result = self.app.send_file(
                str(body.get("receiver", "")),
                str(body.get("fileName", "")),
                str(body.get("contentBase64", "")),
                key,
                expected_sha256=expected_sha,
                image_only=(path == "/v1/messages/image"),
                respond_async=respond_async,
            )
            try:
                result.update(agentx_module("agentx_admin").send_result_fields(result))
            except Exception:
                LOG.exception("send_result_fields failed")
            status = str(result.get("status") or "")
            if status == "failed_retryable":
                return 503, result, None
            if status == "pending":
                headers = None
                if respond_async:
                    headers = {
                        "Preference-Applied": "respond-async",
                        "Location": f"/v1/outbound?key={key}",
                    }
                return 202, result, headers
            return 200, result, None
        if path == "/v1/groups":
            result = self.app.create_group(
                body.get("members"),
                key,
                str(body.get("confirmation") or ""),
            )
            return (503 if result.get("status") == "failed_retryable" else 200), result, None
        return 404, {"error": "Not found"}, None

    def do_POST(self):
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/v1/qr/refresh":
                origin = self.headers.get("Origin", "")
                same_origin = f"http://{self.headers.get('Host', '')}"
                # The browser button may use same-origin sessionless access;
                # remote/API callers must authenticate with the full key.
                if origin:
                    if origin != same_origin:
                        return self._json(HTTPStatus.FORBIDDEN, {"error": "Same-origin request required"})
                elif not self._require_auth(write=True):
                    return
                return self._json(200, self.app.refresh_login_qr())
            path = WRITE_PATH_ALIASES.get(parsed.path, parsed.path)
            query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
            full_only = path in GATED_WRITE_PATHS or path in {
                "/v1/contacts/snapshot", "/v1/admin/search/reindex"}
            role = self._auth_role()
            if role is None or (full_only and role != "full"):
                # drain the (bounded) body first so the client sees the 401/403
                # instead of a connection reset on Windows
                self._drain_body()
            if not self._require_auth(write=full_only):
                return
            body = self._body(FILE_UPLOAD_BODY_MAX_BYTES if path in FILE_UPLOAD_PATHS else 1_000_000)
            admin = getattr(self.app, "admin", None)
            if admin is not None:
                routed = admin.handle("POST", path, query, body, getattr(self, "auth_role", None),
                                      self.headers)
                if routed is not None:
                    return self._json(*routed)
            elif path in self.ADMIN_PATHS:
                return self._json(503, {"error": "agentx_admin is unavailable on this gateway"})
            if path in GATED_WRITE_PATHS:
                return self._gated_write(path, body)
            if path == "/v1/contacts/snapshot":
                # writes only the gateway's own change ledger, never Weixin
                try:
                    result = self.app.contacts_op("agentx_contacts_snapshot", body)
                except BridgeWorkerError as exc:
                    return self._json(worker_error_status(exc), {"error": str(exc)})
                return self._json(409 if isinstance(result, dict) and result.get("ok") is False else 200,
                                  result)
            if path == "/v1/admin/search/reindex":
                if self.app.search_indexer is None:
                    return self._json(503, {"error": "search index module unavailable"})
                return self._json(202, self.app.search_indexer.request_rebuild())
            return self._json(404, {"error": "Not found"})
        except PayloadTooLargeError as exc:
            self.close_connection = True
            return self._json(413, {"error": str(exc)})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        except Exception as exc:
            LOG.exception("POST failed")
            return self._json(503, {"error": f"{type(exc).__name__}: {exc}"})


def main():
    config, api_key = load_or_create_config()
    app = GatewayState(config)
    server = ThreadingHTTPServer((config["bind"], int(config["port"])), Handler)
    server.app = app
    server.api_key = api_key
    server.read_api_key = READ_API_KEY_PATH.read_text(encoding="utf-8").strip()
    LOG.info("Starting WeChat local gateway on %s:%s", config["bind"], config["port"])
    app.initialize_async()
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        app.stop_event.set()
        app.stop_agentx_hooks()
        server.server_close()


if __name__ == "__main__":
    main()
