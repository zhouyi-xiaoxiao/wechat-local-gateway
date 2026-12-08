"""Worker half of the social writes (2026-12-03): database plans, the owner's
command check, the Weixin UI flows, read-backs, cleanup and read-only probes.

Loaded only by bridge_worker subprocesses (``run(db, operation, payload)``),
so a change needs no gateway restart.  The resident half is agentx_social.py.

Click rule: every click that may open a popup goes through
``agentx_ui._post_click`` (PostMessage, never SendMessage), so a modal loop in
Weixin can never block this worker.  Cleanup only ever presses buttons named
取消 / 关闭 or posts WM_CLOSE to the popup's *own* window (never the main
window, never Esc); ``SUBMIT_NAMES`` are never pressed by cleanup.

Unsafe rule: the result is ``unsafe_state`` exactly when
``_PreflightFrame.finish()`` returns a non-empty bad list (chatRestored,
sameChatOpen, windowsAsFound, reopenFoldRestored).  sessionListPosition is
recorded but never makes a run unsafe.
"""
from __future__ import annotations

import html
import json
import os
import re
import time

MODULE_VERSION = "agentx-social-ui/1.1.0"

SOCIAL_OPERATIONS = ("social_plan", "social_preflight", "social_execute", "social_readback",
                     "social_cleanup", "social_probe")

# ------------------------------------------------------------------ names
CARD_TYPE = 42
PROFILE_CLASS = "mmui::ProfileView"
ADD_CONTACT_BUTTON = "添加到通讯录"
SEND_MESSAGE_BUTTON = "发消息"
FRIEND_DIALOG_TITLES = ("申请添加朋友", "添加朋友", "发送添加朋友申请", "朋友验证")
VERIFY_LABELS = ("发送添加朋友申请", "申请信息", "验证信息", "打招呼", "发送添加好友申请")
CHAT_ONLY_NAMES = ("仅聊天",)
CONFIRM_NAMES = ("确定", "发送")
CANCEL_NAMES = ("取消", "Cancel")
CLOSE_NAMES = ("关闭", "Close")
# Never pressed by cleanup (unit tests assert this).
SUBMIT_NAMES = frozenset({"确定", "完成", "发送", "添加到通讯录", "创建新群", "发送邀请", "邀请", "同意",
                          "OK", "Done", "Send"})
# Interactive controls the friend dialog may show; anything else = unseen control -> cancel.
FRIEND_DIALOG_KNOWN = frozenset(set(FRIEND_DIALOG_TITLES) | set(VERIFY_LABELS) | set(CONFIRM_NAMES)
                                | set(CANCEL_NAMES) | set(CLOSE_NAMES) | set(CHAT_ONLY_NAMES) | {
    "聊天、朋友圈、微信运动等", "设置朋友权限", "朋友权限", "备注", "设置备注", "标签", "添加标签", "描述",
    "不让他（她）看", "不看他（她）", "不让他看", "不看他", "不让她看", "不看她", ""})
RATE_WARNING_WORDS = ("频繁", "稍后再试", "操作过于")
ACCOUNT_WARNING_WORDS = ("异常", "验证码", "安全验证", "无法添加", "不支持", "已拒绝", "被限制")
INTERACTIVE_TYPES = ("ButtonControl", "CheckBoxControl", "RadioButtonControl", "HyperlinkControl",
                     "ComboBoxControl", "MenuItemControl")

GROUP_PICKER_CLASS = "mmui::SessionPickerWindow"
CREATE_GROUP_PICKER_NAME = "微信发起群聊"
INVITE_BASELINE_SELECTED = 0          # probe: existing members are not counted as selected
ADD_MEMBER_NAMES = ("添加", "添加成员")
PICKER_CONFIRM_NAMES = ("完成",)
SHARE_HISTORY_WORDS = ("聊天记录", "历史消息", "历史记录", "最近消息")
OWNER_APPROVAL_WORDS = ("群聊邀请确认", "向群主", "群主确认", "群主或群管理员", "群主同意", "邀请理由")
INVITE_CONSENT_WORDS = ("发送邀请", "邀请链接", "需要对方同意", "对方同意后", "邀请卡片")
GROUP_COUNT_RE = re.compile(r"^(?:群成员|聊天成员|成员)?\s*[\(（]\s*(\d{1,4})\s*[\)）]$|^(\d{1,4})\s*人$")

FRIEND_READBACK_S = 8.0
INVITE_READBACK_S = 12.0
POPUP_WAIT_S = 6.0
OWNER_IDLE_DEFAULT_S = 300

# ---- picker identity (round 2): a candidate row is clicked only after two polls
# >= CANDIDATE_STABLE_GAP_S apart showed the same single row and the same result list;
# after the click that row must read back ticked and the selected list must name
# exactly the members ticked so far.
PICKER_ROW_CLASS = "mmui::SearchContactCellView"
SELECTED_LIST_AID = "sp_choice_contact_list"
TOGGLE_TYPES = ("CheckBoxControl", "RadioButtonControl")
CANDIDATE_STABLE_GAP_S = 0.6
CANDIDATE_TIMEOUT_S = 5.0
SELECT_READBACK_S = 2.5

# ---- time after a submit click (round 2).  The worker is killed WORKER_TIMEOUT
# seconds after it started; the step deadline keeps WORKER_CLEANUP_RESERVE_S of
# that for cleanup.  A submit (添加到通讯录 / 完成) starts only when at least
# post_submit_worst_s(kind) + SUBMIT_MARGIN_S is left before the kill, else the
# run stops before submitting (aborted_unsent).  The in-worker readback is cut
# to the time left (the GET readback finishes it later).
WORKER_CLEANUP_RESERVE_S = 25.0       # = agentx_social.WORKER_CLEANUP_RESERVE_S (a test checks)
SUBMIT_MARGIN_S = 20.0                # kept free at the end: restore steps never run into it
INVITE_POPUP_WAIT_S = 8.0
FRIEND_DIALOG_CLOSE_WAIT_S = 5.0
FRIEND_DIALOG_FILL_S = 3.0            # tree read + SetValue + two 0.3 s settles + 仅聊天
UIA_READ_S = 2.0                      # one UIA tree read / dump
POPUP_CLOSE_S = 4.0                   # _press_cancel_or_close: 2 s wait + WM_CLOSE 2 s wait
PICKER_CANCEL_S = 5.0                 # _picker_cancel: 3 s wait + WM_CLOSE 2 s wait
PANEL_TOGGLE_S = 1.0
RESTORE_MIN_S = 20.0                  # reserved for fold-back + re-opening the previous chat; these
                                      # steps are cut to (kill time - SUBMIT_MARGIN_S), see restore_budget
REOPEN_OPEN_S = 6.0                   # finish(): open the previous chat once its cell is in view (not cut)
WINDOW_SETTLE_S = 2.0                 # = agentx_ui.PREFLIGHT_WINDOW_SETTLE_S (a test checks)
READBACK_MIN_S = 2.0                  # one contact.db read
READBACK_GUARD_S = 10.0               # the in-worker readback ends this long before the kill
OURS_POPUPS_MAX = 2                   # windows of ours after a submit (profile + dialog / picker popup)

CLICKS = []   # tests: every click goes through _click(), recorded here

# ---- picker baseline (round 3).  The read-only invite_picker probe writes
# state/social-picker-baseline.json when it reaches the real picker: the Weixin
# build and every toggle-like control (type, class, AutomationId, name).  The
# gateway refuses group-invite preflight/execute (423 pickerBaseline) without a
# usable baseline for the running build and hands the baseline to the worker;
# share_history_state() then fails (picker cancelled) when the picker's toggle
# set differs from it in any way (one added, one gone, none against some).
PICKER_BASELINE_FILE = "social-picker-baseline.json"
WEIXIN_BUILD_FILE = "weixin-build.json"
INVITE_RECOGNISED_POPUPS = ("needsOwnerApproval", "inviteRequiresConsent")


# ------------------------------------------------------------------ plumbing
def _ui():
    import agentx_ui
    return agentx_ui


def _bw():
    return _ui()._bridge()


def _reads():
    import agentx_reads
    return agentx_reads


def _events():
    import agentx_events
    return agentx_events


class Refusal(Exception):
    """Refused before any UI action (dispatchAttempted=false)."""

    def __init__(self, http: int, stage: str, message: str, status: str = "rejected", **extra):
        super().__init__(message)
        self.http, self.stage, self.status, self.extra = http, stage, status, extra


def _click(hwnd: int, control, what: str) -> None:
    """The only click primitive of this module: PostMessage through agentx_ui._post_click."""
    try:
        name = control.Name or ""
    except Exception:
        name = ""
    CLICKS.append({"hwnd": int(hwnd or 0), "name": name, "what": what})
    _ui()._post_click(int(hwnd), control)


def _name(control) -> str:
    try:
        return str(control.Name or "")
    except Exception:
        return ""


def _ctype(control) -> str:
    try:
        return str(control.ControlTypeName or "")
    except Exception:
        return ""


def _cls(control) -> str:
    try:
        return str(control.ClassName or "")
    except Exception:
        return ""


def _aid(control) -> str:
    try:
        return str(control.AutomationId or "")
    except Exception:
        return ""


def _rect(control):
    try:
        r = control.BoundingRectangle
        return [int(r.left), int(r.top), int(r.right), int(r.bottom)]
    except Exception:
        return None


def _all(root, max_depth: int = 30, skip=("session_list",)) -> list:
    return _ui()._find_all(root, lambda c: True, max_depth=max_depth, skip_aids=skip)


def _dump(root, max_depth: int = 20, limit: int = 120, keep=None) -> list:
    """Control types, classes, automation ids and short names; never editor values."""
    rows = []
    for control in _all(root, max_depth=max_depth)[:limit]:
        name = _name(control)
        if keep is not None and not keep(name):
            name = f"<{len(name)} chars>" if name else ""
        rows.append([_ctype(control), _cls(control), _aid(control), name[:40]])
    return rows


def _toggle_state(control):
    """True/False when the control exposes a readable checked state, else None."""
    try:
        pattern = control.GetTogglePattern()
        state = getattr(pattern, "ToggleState", None)
        if state in (0, 1):
            return state == 1
    except Exception:
        pass
    try:
        pattern = control.GetSelectionItemPattern()
        selected = getattr(pattern, "IsSelected", None)
        if isinstance(selected, bool):
            return selected
    except Exception:
        pass
    return None


def owner_idle_seconds():
    try:
        import ctypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        return ((ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0
    except Exception:
        return None


def _since_start() -> float:
    try:
        import psutil
        started = psutil.Process().create_time()
        return max(0.0, time.time() - started)
    except Exception:
        return 0.0


def worker_deadline(payload: dict) -> float:
    """Monotonic time after which no new UI step starts (cleanup keeps its reserve)."""
    budget = float(payload.get("stepBudgetSeconds") or 60.0)
    return time.monotonic() + max(5.0, budget - _since_start())


def hard_deadline(payload: dict) -> float:
    """Monotonic time at which the gateway kills this worker."""
    timeout = payload.get("workerTimeoutSeconds")
    if timeout is None:
        timeout = float(payload.get("stepBudgetSeconds") or 60.0) + WORKER_CLEANUP_RESERVE_S
    return time.monotonic() + float(timeout) - _since_start()


def post_submit_parts(kind: str) -> dict:
    """Every wait that can follow the submit click, in the order the code runs them."""
    if kind == "friendAdd":
        return {"popupWait": POPUP_WAIT_S, "dialogFill": FRIEND_DIALOG_FILL_S,
                "dialogClose": FRIEND_DIALOG_CLOSE_WAIT_S, "latePopups": UIA_READ_S,
                "cleanupPopups": OURS_POPUPS_MAX * POPUP_CLOSE_S, "restore": RESTORE_MIN_S,
                "windowSettle": WINDOW_SETTLE_S, "readback": READBACK_MIN_S}
    return {"popupWait": INVITE_POPUP_WAIT_S, "popupRead": UIA_READ_S,
            "cleanupPopups": OURS_POPUPS_MAX * POPUP_CLOSE_S, "pickerCancel": PICKER_CANCEL_S,
            "panelToggle": PANEL_TOGGLE_S + UIA_READ_S, "restore": RESTORE_MIN_S,
            "windowSettle": WINDOW_SETTLE_S, "readback": READBACK_MIN_S}


def tail_after_restore_s() -> float:
    """What can still run after the cut restore steps: open the chat, settle windows, one readback."""
    return REOPEN_OPEN_S + WINDOW_SETTLE_S + READBACK_MIN_S


def restore_budget(hard, nominal: float, now=None) -> float:
    """Seconds a restore step (seek / fold toggle) may take: nominal, cut to the kill time minus the margin."""
    if hard is None:
        return float(nominal)
    now = time.monotonic() if now is None else now
    return max(0.5, min(float(nominal), hard - now - SUBMIT_MARGIN_S))


def restore_nav(nav: dict, extra: dict, hard) -> None:
    """agentx_ui._restore_session_list with the fold toggle cut by restore_budget."""
    if nav.get("list") is None:
        return
    try:
        if nav["state"].get("foldToggled"):
            extra["foldRestored"] = nav["list"].toggle_fold(time.monotonic() + restore_budget(hard, 20.0))
        nav["list"].to_top()
    except Exception:
        extra["foldRestored"] = False


def fold_back(bw, window, driver, nav: dict, bnav: dict, extra: dict, hard) -> bool:
    """agentx_ui._fold_back_verified with the session-list fold toggle cut by restore_budget."""
    if bnav.get("stickyFold"):
        return _ui()._fold_back_verified(bw, window, driver, nav, bnav, extra)
    restore_nav(nav, extra, hard)
    return not (nav["state"].get("foldToggled") and extra.get("foldRestored") is not True)


def post_submit_worst_s(kind: str) -> float:
    return float(sum(post_submit_parts(kind).values()))


def submit_gate(kind: str, hard: float, now=None) -> dict:
    """Refuse to submit (aborted_unsent, nothing pressed) when the rest of the run may not fit."""
    now = time.monotonic() if now is None else now
    left, need = hard - now, post_submit_worst_s(kind) + SUBMIT_MARGIN_S
    view = {"secondsLeft": round(left, 1), "secondsNeeded": need}
    if left < need:
        raise Refusal(200, "submit_budget", f"only {left:.0f} s left before the worker timeout; a submit needs "
                      f"{need:.0f} s for its dialog, cleanup, restore and readback, so nothing was submitted",
                      status="aborted_unsent", submitBudget=view)
    return view


def submit_point_view(kind: str, payload: dict) -> dict:
    """Preflight: how far into the run the submit point was reached, against what execute allows."""
    elapsed = _since_start()
    timeout = float(payload.get("executeTimeoutSeconds") or 0) or None
    need = post_submit_worst_s(kind) + SUBMIT_MARGIN_S
    view = {"elapsedAtSubmitPoint": round(elapsed, 1), "secondsNeeded": need}
    if timeout:
        view["latestSubmitStart"] = round(timeout - need, 1)
        view["wouldFitExecute"] = elapsed <= timeout - need
    return view


def readback_wait(nominal: float, hard: float, now=None) -> float:
    """In-worker readback wait cut so that the worker still ends well before its kill."""
    now = time.monotonic() if now is None else now
    return max(0.0, min(float(nominal), hard - now - READBACK_GUARD_S))


# ------------------------------------------------------------------ database
def _contact_conns(db):
    unkeyed = set(getattr(db, "unkeyed", []) or [])
    for rel, path, _ in db._db_files:
        if os.path.basename(path) == "contact.db" and rel not in unkeyed:
            yield db._open(rel)


def contact_rows(db) -> list:
    for conn in _contact_conns(db):
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(contact)")}
            want = [c for c in ("username", "local_type", "alias", "encrypt_username", "verify_flag", "remark",
                                "nick_name", "delete_flag") if c in cols]
            rows = conn.execute(f"SELECT {', '.join(want)} FROM contact").fetchall()
            return [dict(zip(want, row)) for row in rows]
        finally:
            conn.close()
    raise RuntimeError("contact.db is not readable")


def display_name(row: dict) -> str:
    """What Weixin's pickers show: the remark when set, else the nickname, without outer spaces."""
    remark = str(row.get("remark") or "").strip()
    return remark if remark else str(row.get("nick_name") or "").strip()


def is_official(row: dict) -> bool:
    user = str(row.get("username") or "")
    return user.startswith("gh_") or int(row.get("verify_flag") or 0) != 0


def is_personal_friend(row: dict) -> bool:
    user = str(row.get("username") or "")
    return (int(row.get("local_type") or 0) == 1 and not user.endswith("@chatroom") and not is_official(row)
            and user not in ("filehelper", "weixin", "fmessage", "floatbottle", "medianote")
            and not int(row.get("delete_flag") or 0))


def friend_usernames(db) -> list:
    return sorted(r["username"] for r in contact_rows(db) if int(r.get("local_type") or 0) == 1)


def _v3(value) -> str:
    return str(value or "").split("@", 1)[0]


def _attr(xml: str, name: str) -> str:
    match = re.search(r'\b' + re.escape(name) + r'="([^"]*)"', xml)
    return html.unescape(match.group(1)) if match else ""


def _sender(conn, real_sender_id) -> str:
    try:
        row = conn.execute("SELECT user_name FROM Name2Id WHERE rowid=?", (int(real_sender_id or 0),)).fetchone()
        return str(row[0]) if row else ""
    except Exception:
        return ""


def find_card(db, chat: str, local_id: int, nickname: str) -> dict:
    """The card message ``local_id`` in ``chat`` (sent by ``chat``), checked strictly."""
    reads = _reads()
    me = reads.self_username(db)
    hits, cards, last_seq = [], [], 0
    with reads.Shards(db, me) as shards:
        for rel, conn, self_id, table in shards.holding(chat):
            top = conn.execute(f'SELECT MAX(sort_seq) FROM "{table}"').fetchone()[0]
            last_seq = max(last_seq, int(top or 0))
            row = conn.execute(
                f'SELECT local_id, local_type, real_sender_id, create_time, sort_seq, message_content '
                f'FROM "{table}" WHERE local_id=?', (int(local_id),)).fetchone()
            if row is not None:
                hits.append((rel, _sender(conn, row[2]), int(row[2] or 0) == self_id, tuple(row),
                             reads.decode_text(row[5])))
            for card in conn.execute(
                    f'SELECT local_id, sort_seq, message_content FROM "{table}" '
                    f"WHERE (local_type & 4294967295)=?", (CARD_TYPE,)):
                if _attr(reads.decode_text(card[2]), "nickname") == nickname:
                    cards.append((int(card[1] or 0), int(card[0])))
    if not hits:
        raise Refusal(422, "card_lookup", "no message with this localId in the chat")
    typed = [h for h in hits if (int(h[3][1] or 0) & 0xFFFFFFFF) == CARD_TYPE]
    if len(typed) != 1:
        raise Refusal(422, "card_lookup", f"localId matches {len(typed)} card messages (need exactly one)")
    rel, sender, from_self, row, body = typed[0]
    if from_self or sender != chat:
        raise Refusal(422, "card_lookup", "the card was not sent by the chat's contact")
    if _attr(body, "nickname") != nickname:
        raise Refusal(422, "card_lookup", "the card's nickname is not expectedNickname")
    username = _attr(body, "username")
    if not username.startswith("v3_") and not username.startswith("wxid_"):
        raise Refusal(422, "card_lookup", "the card does not carry a person's username")
    if int(_attr(body, "certflag") or 0) != 0:
        raise Refusal(422, "card_lookup", "the card is an official/certified account, not a person")
    cards.sort()
    return {
        "localId": int(row[0]), "sortSeq": int(row[4] or 0), "createTime": int(row[3] or 0),
        "nickname": nickname, "aliasPresent": bool(_attr(body, "alias")),
        "scene": _attr(body, "scene"), "certflag": _attr(body, "certflag") or "0",
        "sameNicknameCards": len(cards), "isLatestCard": bool(cards) and cards[-1][1] == int(row[0]),
        "isLatestMessage": int(row[4] or 0) == last_seq,
        "_v3": _v3(username),
    }


def session_unread(db, user: str):
    try:
        return _bw()._session_unread(db, user)
    except Exception:
        return None


def plan_friend(db, req: dict) -> dict:
    src = req["source"]
    try:
        card = find_card(db, src["chatId"], src["localId"], req["expectedNickname"])
    except Refusal as exc:
        return {"refused": str(exc), "stage": exc.stage}
    refused = None
    if card["sameNicknameCards"] != 1:
        refused = f"{card['sameNicknameCards']} cards with this nickname in the chat (need exactly one)"
    elif not card["isLatestCard"]:
        refused = "a newer card with the same nickname exists"
    rows = contact_rows(db)
    v3 = card.pop("_v3")
    already = [r for r in rows if int(r.get("local_type") or 0) == 1 and _v3(r.get("encrypt_username")) == v3]
    same_name = [r for r in rows if display_name(r) == req["expectedNickname"]
                 or str(r.get("nick_name") or "").strip() == req["expectedNickname"]]
    unread = session_unread(db, src["chatId"])
    out = {"card": card, "cardSha": __import__("hashlib").sha256(v3.encode()).hexdigest()[:12],
           "alreadyFriend": bool(already), "friendWxid": already[0]["username"] if len(already) == 1 else None,
           "sameNameContacts": len(same_name),
           "sameNameOfficialAccounts": sum(1 for r in same_name if is_official(r)),
           "chatUnread": unread if isinstance(unread, int) else str(unread),
           "encryptUsernameColumn": any("encrypt_username" in r for r in rows[:1])}
    if refused:
        out["refused"] = refused
    if already:
        out["alreadyDone"] = True
    if isinstance(unread, int) and unread > 0:
        out["note"] = "the chat has unread messages; preflight/execute refuse to open it (opening marks them read)"
    return out


def group_snapshot(db, group_id: str) -> dict:
    for conn in _contact_conns(db):
        try:
            rooms = sorted(r[0] for r in conn.execute("SELECT username FROM chat_room"))
            room = conn.execute("SELECT id, owner FROM chat_room WHERE username=?", (group_id,)).fetchone()
            members = []
            if room is not None:
                members = sorted(r[0] for r in conn.execute(
                    "SELECT c.username FROM chatroom_member m JOIN contact c ON c.id=m.member_id WHERE m.room_id=?",
                    (room[0],)))
            return {"rooms": rooms, "members": members, "owner": room[1] if room else None,
                    "present": room is not None}
        finally:
            conn.close()
    raise RuntimeError("contact.db is not readable")


def latest_seq(db, chat: str) -> int:
    reads = _reads()
    best = 0
    with reads.Shards(db, reads.self_username(db)) as shards:
        for rel, conn, self_id, table in shards.holding(chat):
            top = conn.execute(f'SELECT MAX(sort_seq) FROM "{table}"').fetchone()[0]
            best = max(best, int(top or 0))
    return best


def plan_invite(db, req: dict, limits: dict | None = None) -> dict:
    limits = limits or {}
    gid = req["groupId"]
    rows = contact_rows(db)
    by_user = {r["username"]: r for r in rows}
    snap = group_snapshot(db, gid)
    out = {"group": {"present": snap["present"]}, "members": [], "toAdd": []}
    if not snap["present"] or gid not in by_user:
        out["refused"] = "the group is not in the local profile"
        return out
    shown = display_name(by_user[gid])
    me = _reads().self_username(db)
    out["group"].update({"displayName": shown, "nameMatches": shown == req["expectedGroupName"],
                         "memberCount": len(snap["members"]), "ownerIsMe": snap["owner"] == me,
                         "unread": session_unread(db, gid)})
    refusals = []
    if shown != req["expectedGroupName"]:
        refusals.append("the group's display name is not expectedGroupName")
    max_size = int(limits.get("groupInviteMaxGroupSize") or 35)
    if len(snap["members"]) + len(req["members"]) > max_size:
        refusals.append(f"the group would exceed {max_size} members (large groups need invite cards)")
    friends = [r for r in rows if is_personal_friend(r)]
    for member in req["members"]:
        user, expected = member["username"], member["expectedName"]
        row = by_user.get(user)
        info = {"username": user, "expectedName": expected}
        if row is None:
            info["problem"] = "not in the local contact table"
        else:
            name = display_name(row)
            same_friends = [r["username"] for r in friends if display_name(r) == expected]
            same_official = [r["username"] for r in rows if is_official(r)
                             and (display_name(r) == expected or str(r.get("nick_name") or "").strip() == expected)]
            info.update({"displayName": name, "isFriend": is_personal_friend(row),
                         "sameNameFriends": len(same_friends), "sameNameOfficialAccounts": len(same_official),
                         "alreadyMember": user in snap["members"]})
            if not is_personal_friend(row):
                info["problem"] = "not a personal friend (local_type=1, not an official account)"
            elif name != expected:
                info["problem"] = "display name (remark, else nickname, stripped) is not expectedName"
            elif same_friends != [user]:
                info["problem"] = f"display name is shared by {len(same_friends)} friends; the picker cannot tell them apart"
        if info.get("problem"):
            refusals.append(f"{expected}: {info['problem']}")
        out["members"].append(info)
        if not info.get("alreadyMember") and not info.get("problem"):
            out["toAdd"].append(user)
    if not refusals and not out["toAdd"]:
        out["alreadyDone"] = True
    if refusals:
        out["refused"] = "; ".join(refusals)
    out["snapshotSize"] = {"rooms": len(snap["rooms"]), "members": len(snap["members"])}
    return out


# ------------------------------------------------------------------ command check
def social_command_check(db, kind: str, req: dict, seq: str, max_age: int = 600, now=None) -> dict:
    """Is ``seq`` the owner's own hand-typed /加好友 or /拉群 command for exactly this request?

    Names must be exactly equal (no substring match); the member set must be
    exactly the requested set.  Read-only.
    """
    events, reads = _events(), _reads()
    now = int(time.time() if now is None else now)
    match = events.CURSOR_RE.fullmatch(str(seq or "").strip())
    if not match or match.group(2) is None:
        return {"ok": False, "reason": "seq must be s:<sort_seq>:<shard>:<local_id>"}
    sort_seq, shard, local_id = int(match.group(1)), int(match.group(2)), int(match.group(3))
    me = reads.self_username(db)
    row, from_self = None, False
    with reads.Shards(db, me) as shards:
        for rel, conn, self_id, table in shards.holding(events.FILEHELPER):
            if events.shard_no(rel) != shard:
                continue
            row = conn.execute(
                "SELECT local_id, local_type, sort_seq, real_sender_id, create_time, message_content "
                f'FROM "{table}" WHERE local_id = ? AND sort_seq = ? LIMIT 1', (local_id, sort_seq)).fetchone()
            if row is not None:
                from_self = int(row[3] or 0) == self_id
                break
    if row is None:
        return {"ok": False, "reason": "no filehelper message at this seq"}
    if not from_self:
        return {"ok": False, "reason": "the message at this seq was not typed by the owner"}
    text = events.command_text(row[1], row[5])
    if text is None:
        return {"ok": False, "reason": "the message at this seq is not a text command"}
    canonical = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    digest = events.text_sha256(canonical)
    created = int(row[4] or 0)
    if events._gateway_sent(digest, created, events._outbound_hashes(events.FILEHELPER)):
        return {"ok": False, "reason": "the message at this seq was sent by the gateway, not typed by the owner"}
    age = now - created
    if age > int(max_age) or age < -120:
        return {"ok": False, "reason": f"the command is {int(age)} s old (limit {int(max_age)} s)"}
    return match_command(kind, req, canonical) | {"ageSeconds": int(age), "textSha256": digest}


def match_command(kind: str, req: dict, text: str) -> dict:
    stripped = text.strip()
    if stripped.startswith("／"):
        stripped = "/" + stripped[1:]
    if "\n" in stripped:
        return {"ok": False, "reason": "the command must be one line"}
    tokens = stripped.split()
    if not tokens:
        return {"ok": False, "reason": "empty command"}
    if kind == "friendAdd":
        verb = "/加好友"
        if tokens[0] != verb:
            return {"ok": False, "reason": f"the command is not {verb} <昵称>"}
        name = stripped[len(verb):].strip()
        if name != req["expectedNickname"]:
            return {"ok": False, "reason": "the command names a different nickname (exact match required)"}
        return {"ok": True, "verb": verb}
    verb = "/拉群"
    if tokens[0] != verb:
        return {"ok": False, "reason": f"the command is not {verb} <群名> <成员…>"}
    if len(tokens) < 3:
        return {"ok": False, "reason": "the command must name the group and at least one member"}
    if tokens[1] not in (req["expectedGroupName"], req["groupId"]):
        return {"ok": False, "reason": "the command names a different group (exact match required)"}
    names = tokens[2:]
    wanted = sorted(m["expectedName"] for m in req["members"])
    if len(set(names)) != len(names) or sorted(names) != wanted:
        return {"ok": False, "reason": "the command's member names are not exactly the requested members"}
    return {"ok": True, "verb": verb}


# ------------------------------------------------------------------ frame
def _frame_class():
    """agentx_ui._PreflightFrame whose re-open (seek + fold-back) is cut by restore_budget."""
    ui = _ui()

    class SocialPreflightFrame(ui._PreflightFrame):
        hard = None

        def reopen(self) -> tuple:
            user, target = self.restore_plan
            nav = {"list": None, "state": {}}
            fold = {}
            try:
                if target.get("isGroup"):
                    ui._bring_group_into_view(self.bw, self.db, self.driver, self.window, user, target, nav,
                                              budget=restore_budget(self.hard, ui.PREFLIGHT_SEEK_BUDGET_S))
                self.bw._open_chat_window_message(self.driver, self.window, target)
            finally:
                restore_nav(nav, fold, self.hard)
                fold_ok = (fold.get("foldRestored") is True) if nav["state"].get("foldToggled") else None
                if fold_ok is not None:
                    self.extra["reopenFoldRestored"] = fold_ok
            return ui._same_title(self.chat_title(), self.chat0), fold_ok

    return SocialPreflightFrame


class SocialFrame:
    """agentx_ui._PreflightFrame with the social step budget and the cut restore."""

    def __init__(self, db, report, deadline: float, hard=None):
        self.frame = _frame_class()(_bw(), db, report)
        self.frame.hard = hard
        self.deadline = deadline

    def attach(self):
        self.frame.attach()
        self.frame.deadline = self.deadline

    def __getattr__(self, name):
        return getattr(self.frame, name)


def _run_in_frame(db, report, deadline, opens_chat_target, body, looks_open=None, hard=None):
    """Attach, plan the restore, run ``body(frame)``; returns (stage, error, bad, dispatched-info)."""
    ui = _ui()
    bw = _bw()
    holder = SocialFrame(db, report, deadline, hard)
    frame = holder.frame
    stage, error, attached, bad = "complete", None, False, []
    outcome = {}
    try:
        holder.attach()
        attached = True
        report.check("uiaAttach", True, "Weixin main window attached")
        if opens_chat_target is not None:
            plan = ui._chat_restore_plan(bw, db, frame.chat0)
            shown = bool(looks_open(frame.chat0)) if looks_open is not None else plan[0] == opens_chat_target
            if shown and plan[0] == opens_chat_target:
                report.check("targetAlreadyOpen", True, "the open chat is the target's own session")
            elif shown:
                # same title, other session: navigation could be skipped onto the wrong chat
                raise ui.UiStepError("the open chat shows the target's title but is another session",
                                     "restore_plan")
            else:
                frame.restore_plan = plan
                report.check("restorePlan", True, "the chat open now can be re-opened afterwards")
        returned = body(frame, outcome)
        if returned:
            stage = returned
    except Refusal as exc:
        stage, error = exc.stage, str(exc)
        outcome.setdefault("refusal", exc)
        report.check(exc.stage, False, error)
    except ui.UiStepError as exc:
        stage, error = exc.stage, str(exc)
        report.check(exc.stage, False, error)
    except Exception as exc:
        stage, error = "ui", f"{type(exc).__name__}: {exc}"
        report.check("ui", False, error)
    finally:
        cleanup = outcome.get("cleanup")
        if cleanup is not None:
            try:
                outcome["cleanupReport"] = cleanup()
            except Exception as exc:
                outcome["cleanupReport"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
            if not cleanup_ok(outcome["cleanupReport"]):
                # a window of ours left open (or the fold not put back) makes the run unsafe
                frame.bad.append("socialCleanup")
                report.check("socialCleanup", False, "a picker/profile/dialog of this run was not closed")
        if attached:
            bad = frame.finish()
        else:
            ui._ESC_FORBIDDEN.discard(frame.hwnd)
            bad = list(frame.bad)
    return stage, error, bad, outcome


def _guard_common(db, payload: dict, kind: str, target: str):
    bw = _bw()
    blocked = bw._writes_block_reason("friendAdd" if kind == "friendAdd" else "groupInvite", target)
    if blocked:
        raise Refusal(423, "writes_paused", blocked, status="blocked")
    idle = owner_idle_seconds()
    need = float(payload.get("ownerIdleSeconds") if payload.get("ownerIdleSeconds") is not None
                 else OWNER_IDLE_DEFAULT_S)
    if need > 0 and (idle is None or idle < need):
        raise Refusal(423, "owner_active",
                      f"the owner used this PC {idle if idle is None else int(idle)} s ago (need {int(need)} s idle)",
                      status="blocked")


def running_weixin_build(home=None):
    """Build of the running Weixin as the gateway recorded it (state/weixin-build.json, live only)."""
    home = home if home is not None else _bw().RUNTIME_HOME
    try:
        data = json.loads((home / "state" / WEIXIN_BUILD_FILE).read_text(encoding="utf-8"))
    except Exception:
        return None
    build = data.get("build") if isinstance(data, dict) else None
    if data.get("live") is not True or not isinstance(build, str) or not build:
        return None
    return build


def picker_baseline_guard(payload: dict, home=None) -> dict:
    """Worker-side copy of the gateway's pickerBaseline gate (refused before any UI action)."""
    base = payload.get("pickerBaseline")
    if not isinstance(base, dict) or base.get("reachedPicker") is not True \
            or not isinstance(base.get("toggles"), list) or not base.get("weixinBuild"):
        raise Refusal(423, "picker_baseline", "no usable picker baseline was passed (run the read-only "
                      "invite_picker probe first)", status="blocked", blockedBy="pickerBaseline")
    build = running_weixin_build(home)
    if build is None or build != base.get("weixinBuild"):
        raise Refusal(423, "picker_baseline", f"the picker baseline was taken on Weixin {base.get('weixinBuild')}, "
                      f"the running build is {build}", status="blocked", blockedBy="pickerBaseline")
    return base


def write_picker_baseline(home, picker, share: dict, group_id: str) -> dict:
    """Probe only: record the real picker's toggle set for the running Weixin build."""
    build = running_weixin_build(home)
    if build is None:
        return {"written": False, "reason": "the running Weixin build is unknown (state/weixin-build.json)"}
    if _cls(picker) != GROUP_PICKER_CLASS or _name(picker) == CREATE_GROUP_PICKER_NAME:
        return {"written": False, "reason": f"not the invite picker ({_cls(picker)[:40]})"}
    toggles = [dict(zip(("type", "class", "aid", "name"), toggle_signature(x)),
                    checked=x.get("checked")) for x in share.get("states") or [] if "checked" in x]
    record = {"schema": 1, "writtenAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "weixinBuild": build, "reachedPicker": True, "pickerClass": _cls(picker)[:60],
              "pickerName": _name(picker)[:30], "probeGroup": "…" + str(group_id)[-4:],
              "toggles": toggles, "toggleCount": len(toggles),
              "shareHistoryOk": bool(share.get("ok")), "shareHistoryReason": share.get("reason"),
              "mentionsChatHistory": int(share.get("found") or 0),
              # a picker exposing no toggle at all cannot prove there is no hidden option:
              # the owner looks at it by eye and sets this to true by hand
              "ownerConfirmedNoHiddenOption": False}
    path = home / "state" / PICKER_BASELINE_FILE
    if path.exists():
        os.replace(path, path.with_name(path.name + ".prev"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return {"written": True, "weixinBuild": build, "toggleCount": len(toggles),
            "shareHistoryOk": record["shareHistoryOk"]}


# ------------------------------------------------------------------ popup helpers
def _press_cancel_or_close(hwnd: int, root=None) -> dict:
    """Cleanup for one popup: 取消 / 关闭 buttons only, else WM_CLOSE to that window."""
    import uiautomation as auto
    ui = _ui()
    report = {"hwnd": int(hwnd)}
    if int(hwnd) in ui._ESC_FORBIDDEN:
        report["skipped"] = "main window"
        return report
    try:
        root = root or auto.ControlFromHandle(int(hwnd))
        buttons = [c for c in _all(root, max_depth=20) if _ctype(c) == "ButtonControl"
                   and _name(c) in CANCEL_NAMES + CLOSE_NAMES]
        cancel = [c for c in buttons if _name(c) in CANCEL_NAMES] or buttons
        if cancel:
            assert _name(cancel[0]) not in SUBMIT_NAMES
            _click(int(hwnd), cancel[0], "cleanup:" + _name(cancel[0]))
            report["pressed"] = _name(cancel[0])
            if ui._wait_gone(int(hwnd), 2.0):
                report["closed"] = True
                return report
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"[:120]
    report["closed"] = _post_close(int(hwnd))
    return report


def _post_close(hwnd: int) -> bool:
    ui = _ui()
    if int(hwnd) in ui._ESC_FORBIDDEN:
        return False
    try:
        import win32con
        import win32gui
        win32gui.PostMessage(int(hwnd), win32con.WM_CLOSE, 0, 0)
    except Exception:
        return False
    return ui._wait_gone(int(hwnd), 2.0)


def _texts(root) -> list:
    return [_name(c) for c in _all(root, max_depth=25) if _name(c)]


def ours_kind(root):
    """What kind of window of *this* module ``root`` is, or None.

    Only these are ever pressed 取消/关闭 or sent WM_CLOSE by cleanup: the
    member picker, a profile card, the friend-request dialog and the popups
    this module classifies (owner approval, invite consent, rate warning).
    Anything else (a call window, another prompt, a chat window the owner
    opened) is left alone; finish() then reports windowsAsFound.
    """
    ui = _ui()
    if _cls(root) == GROUP_PICKER_CLASS:
        return "picker"
    if ui._find_all(root, lambda c: _cls(c) == PROFILE_CLASS, max_depth=4):
        return "profile"
    if _find_friend_dialog(root) is not None:
        return "friendDialog"
    texts = _texts(root)
    kind = classify_popup(texts)
    if kind != "unknown":
        return kind
    if any(w in " ".join(texts) for w in RATE_WARNING_WORDS):
        return "rateWarning"
    return None


def cleanup_new_windows(tops_before: set, skip=()) -> dict:
    """In-flow cleanup: close new windows of ours only; record the others and leave them."""
    import uiautomation as auto
    ui = _ui()
    out = {"popups": [], "notOurs": []}
    for hwnd in [h for h in ui._weixin_top_windows() if h not in tops_before and h not in skip]:
        try:
            kind = ours_kind(auto.ControlFromHandle(hwnd))
        except Exception:
            kind = None
        if kind:
            out["popups"].append(dict(_press_cancel_or_close(hwnd), kind=kind))
        else:
            out["notOurs"].append({"hwnd": int(hwnd), "left": "not a window of this run; not touched"})
    return out


def cleanup_ok(rep) -> bool:
    if not isinstance(rep, dict) or rep.get("error"):
        return False
    if any(not p.get("closed") and not p.get("skipped") for p in rep.get("popups") or []):
        return False
    if rep.get("pickerClosed") is False or rep.get("foldRestored") is False or rep.get("foldError"):
        return False
    return True


# ------------------------------------------------------------------ friend flow
def _card_row(window, nickname: str):
    """The unique visible message row whose Name mentions the card's nickname."""
    ui = _ui()
    lists = ui._find_all(window, lambda c: _aid(c) == "chat_message_list", max_depth=40, skip_aids=())
    if len(lists) != 1:
        raise Refusal(422, "message_list", f"expected one chat message list, found {len(lists)}")
    rows = [c for c in lists[0].GetChildren() if nickname in _name(c)]
    if len(rows) != 1:
        raise Refusal(422, "card_row", f"{len(rows)} visible message rows mention the card (need exactly one)")
    return lists[0], rows[0]


def card_click_target(row, nickname: str):
    """The card bubble inside ``row``: a descendant narrower than the row whose Name
    mentions the nickname (never the row's own centre, which may be empty space)."""
    row_rect = _rect(row)
    found = []
    for control in _all(row, max_depth=12, skip=()):
        rect = _rect(control)
        if not rect or not row_rect or rect[2] <= rect[0] or rect[3] <= rect[1]:
            continue
        if nickname in _name(control) and (rect[2] - rect[0]) < 0.8 * (row_rect[2] - row_rect[0]):
            found.append((rect[2] - rect[0]) * (rect[3] - rect[1]))
            found[-1] = (found[-1], control)
    if not found:
        raise Refusal(422, "card_bubble", "no card bubble control inside the message row")
    found.sort(key=lambda item: item[0])
    # the largest narrower control that mentions the nickname = the bubble; nested
    # labels inside it are smaller.  Require one candidate at the largest size.
    biggest = found[-1][0]
    top = [c for area, c in found if area == biggest]
    if len(top) != 1:
        raise Refusal(422, "card_bubble", f"{len(top)} card bubble candidates")
    return top[0]


def _profile_checks(profile_root, nickname: str) -> dict:
    controls = _all(profile_root, max_depth=25)
    names = [_name(c) for c in controls]
    add = [c for c in controls if _name(c) == ADD_CONTACT_BUTTON and "Button" in (_ctype(c) + _cls(c))]
    send = [c for c in controls if _name(c) == SEND_MESSAGE_BUTTON and "Button" in (_ctype(c) + _cls(c))]
    return {"nicknameShown": nickname in names, "add": add, "send": send}


def _find_friend_dialog(root):
    """Controls of the 申请添加朋友 dialog inside ``root`` or None."""
    names = _texts(root)
    if any(n in FRIEND_DIALOG_TITLES or n in VERIFY_LABELS for n in names):
        return root
    return None


def handle_friend_dialog(dialog_root, hwnd: int, verify_text: str, permission: str, outcome: dict) -> str:
    """Strictly recognise and fill the request dialog; press 确定 only if every check passes.

    Returns 'sent' after 确定, else raises Refusal(stage …) with requestSent=false
    after pressing 取消 (cleanup)."""
    controls = _all(dialog_root, max_depth=25)
    outcome["controlDump"] = _dump(dialog_root, keep=lambda n: n in FRIEND_DIALOG_KNOWN or len(n) <= 8)
    names = [_name(c) for c in controls]
    joined = " ".join(names)
    if any(w in joined for w in RATE_WARNING_WORDS):
        outcome["rateWarning"] = next(w for w in RATE_WARNING_WORDS if w in joined)
        raise Refusal(200, "rate_warning", "Weixin shows a rate warning", status="aborted_unsent")
    if any(w in joined for w in ACCOUNT_WARNING_WORDS):
        raise Refusal(200, "account_warning", "the dialog shows a warning", status="aborted_unsent")
    if not any(n in FRIEND_DIALOG_TITLES for n in names):
        raise Refusal(200, "dialog_title", "the dialog title is not one of the known request titles",
                      status="aborted_unsent")
    unknown = sorted({_name(c) for c in controls if _ctype(c) in INTERACTIVE_TYPES
                      and _name(c) not in FRIEND_DIALOG_KNOWN})
    if unknown:
        outcome["unknownControls"] = unknown[:10]
        raise Refusal(200, "unknown_control", "the dialog has controls never seen before", status="aborted_unsent")
    # verify text editor: the EditControl right after a VERIFY_LABELS label
    edits, last_label = [], ""
    for c in controls:
        if _ctype(c) == "EditControl":
            if last_label in VERIFY_LABELS or _name(c) in VERIFY_LABELS:
                edits.append(c)
        elif _name(c):
            last_label = _name(c)
    if len(edits) != 1:
        raise Refusal(200, "verify_field", f"{len(edits)} verify-text fields (need exactly one)",
                      status="aborted_unsent")
    edit = edits[0]
    try:
        value = edit.GetValuePattern()
        if value.Value != verify_text:
            value.SetValue(verify_text)
            time.sleep(0.3)
        if edit.GetValuePattern().Value != verify_text:
            raise Refusal(200, "verify_readback", "the verify text did not read back", status="aborted_unsent")
    except Refusal:
        raise
    except Exception as exc:
        raise Refusal(200, "verify_readback", f"verify text not writable ({type(exc).__name__})",
                      status="aborted_unsent")
    outcome["verifyTextReadBack"] = True
    if permission == "chatOnly":
        radios = [c for c in controls if _name(c) in CHAT_ONLY_NAMES and _ctype(c) != "TextControl"]
        if len(radios) != 1:
            raise Refusal(200, "permission", f"{len(radios)} 仅聊天 options (need exactly one)",
                          status="aborted_unsent")
        radio = radios[0]
        if _toggle_state(radio) is not True:
            try:
                radio.GetSelectionItemPattern().Select()
            except Exception:
                try:
                    radio.GetTogglePattern().Toggle()
                except Exception:
                    _click(hwnd, radio, "permission:仅聊天")
            time.sleep(0.3)
        if _toggle_state(radio) is not True:
            raise Refusal(200, "permission_readback", "仅聊天 is not selected or its state is unreadable",
                          status="aborted_unsent")
        outcome["permissionReadBack"] = "chatOnly"
    confirms = [c for c in controls if _ctype(c) == "ButtonControl" and _name(c) in CONFIRM_NAMES]
    if len(confirms) != 1:
        raise Refusal(200, "confirm_button", f"{len(confirms)} confirm buttons (need exactly one)",
                      status="aborted_unsent")
    outcome["dispatchAttempted"] = True
    _click(hwnd, confirms[0], "friend:" + _name(confirms[0]))
    outcome["confirmPressed"] = True
    return "sent"


def friend_flow(db, payload: dict) -> dict:
    """preflight / execute of one friend request from a card."""
    import uiautomation as auto
    ui, bw = _ui(), _bw()
    req = payload["request"]
    mode = payload["mode"]
    chat, nickname = req["source"]["chatId"], req["expectedNickname"]
    report = ui._PreflightReport("friendAdd")
    result = {"mode": mode, "dispatchAttempted": False, "requestSent": False, "verified": False}
    try:
        if mode == "execute":
            check = social_command_check(db, "friendAdd", req, payload["commandSeq"],
                                         int(payload.get("commandMaxAgeSeconds") or 600))
            if not check.get("ok"):
                raise Refusal(403, "user_command", "execute runs only on your own /加好友 command: "
                              + str(check.get("reason")))
            result["commandCheck"] = {"ok": True, "ageSeconds": check.get("ageSeconds")}
        _guard_common(db, payload, "friendAdd", chat)
        card = find_card(db, chat, req["source"]["localId"], nickname)
        v3 = card.pop("_v3")
        if card["sameNicknameCards"] != 1 or not card["isLatestCard"]:
            raise Refusal(422, "card_lookup", "the card is not the chat's only/latest card with this nickname")
        unread = session_unread(db, chat)
        if not isinstance(unread, int) or unread:
            raise Refusal(409, "unread", f"the chat has unread messages or no session row ({unread}); "
                          "opening it would change it")
        already = [r for r in contact_rows(db) if int(r.get("local_type") or 0) == 1
                   and _v3(r.get("encrypt_username")) == v3]
        if already:
            return dict(result, status="verified" if mode == "execute" else "preflight_ok", alreadyFriend=True,
                        friendWxid=already[0]["username"], verified=True, stage="already_friend")
        target = dict(bw.resolve_send_target(db, chat))
    except Refusal as exc:
        return dict(result, status=exc.status, stage=exc.stage, error=str(exc), httpStatus=exc.http, **exc.extra)
    deadline = worker_deadline(payload)
    hard = hard_deadline(payload)
    snapshot = {"friends": friend_usernames(db) if mode == "execute" else None, "cardV3": v3, "nickname": nickname}
    tops_before = set()

    def body(frame, outcome):
        nonlocal tops_before
        frame.step("navigate")
        frame.extra["chatNavigationRequired"] = bool(bw._open_chat_window_message(frame.driver, frame.window, target))
        ci = frame.driver._chat_input(frame.window)
        if ci is None or ui.normalize_title(bw._chat_input_title(ci.Name)) != ui.normalize_title(target["expectedName"]):
            raise ui.UiStepError("Weixin did not open the exact contact chat", "navigate")
        report.check("chatOpened", True, "the card sender's chat is open")
        frame.step("card_row")
        _, row = _card_row(frame.window, nickname)
        bubble = card_click_target(row, nickname)
        report.check("cardBubble", True, f"{_cls(bubble)} inside {_cls(row)}")
        tops_before = set(ui._weixin_top_windows())
        # only windows of this run (profile card, request dialog, classified popups) are closed
        outcome["cleanup"] = lambda: cleanup_new_windows(tops_before)
        frame.step("profile_open")
        _click(frame.hwnd, bubble, "card bubble")
        profiles = ui._wait_new_top(tops_before, 4.0, accept=lambda r: bool(
            ui._find_all(r, lambda c: _cls(c) == PROFILE_CLASS, max_depth=4)))
        if len(profiles) != 1:
            raise ui.UiStepError(f"expected one profile card, found {len(profiles)}", "profile_open")
        profile_hwnd = profiles[0]
        profile = auto.ControlFromHandle(profile_hwnd)
        checks = _profile_checks(profile, nickname)
        report.check("profileNickname", checks["nicknameShown"], "profile card shows the card's nickname")
        if not checks["nicknameShown"]:
            raise ui.UiStepError("the profile card does not show the card's nickname", "profile_identity")
        if checks["send"] and not checks["add"]:
            outcome["profileShowsSendMessage"] = True
            raise ui.UiStepError("the profile shows 发消息 (already a friend?)", "profile_state")
        if len(checks["add"]) != 1:
            raise ui.UiStepError(f"{len(checks['add'])} 添加到通讯录 buttons", "profile_add_button")
        report.check("addButton", True, "添加到通讯录 present (not pressed in preflight)")
        if mode != "execute":
            outcome["submitBudget"] = submit_point_view("friendAdd", payload)
            return None
        frame.step("add_contact")
        try:
            outcome["submitBudget"] = submit_gate("friendAdd", hard)
        except Refusal as exc:
            outcome["submitBudget"] = exc.extra.get("submitBudget")
            raise
        tops_profile = set(ui._weixin_top_windows())
        outcome["dispatchAttempted"] = True
        _click(profile_hwnd, checks["add"][0], "profile:" + ADD_CONTACT_BUTTON)
        end = time.monotonic() + POPUP_WAIT_S
        dialog_hwnd, dialog_root = 0, None
        while time.monotonic() < end:
            fresh = [h for h in ui._weixin_top_windows() if h not in tops_profile]
            for hwnd in fresh:
                root = auto.ControlFromHandle(hwnd)
                if _find_friend_dialog(root) is not None:
                    dialog_hwnd, dialog_root = hwnd, root
                    break
            if dialog_root is None and ui._visible(profile_hwnd):
                inner = _find_friend_dialog(auto.ControlFromHandle(profile_hwnd))
                if inner is not None:
                    dialog_hwnd, dialog_root = profile_hwnd, inner
            if dialog_root is not None:
                break
            if fresh:
                outcome["unknownPopup"] = _dump(auto.ControlFromHandle(fresh[0]), keep=lambda n: len(n) <= 8)
                raise Refusal(200, "unknown_popup", "an unknown window opened after 添加到通讯录",
                              status="aborted_unsent")
            if ui._visible(profile_hwnd):
                now_checks = _profile_checks(auto.ControlFromHandle(profile_hwnd), nickname)
                if now_checks["send"] and not now_checks["add"]:
                    outcome["noDialogSendButton"] = True
                    return None
            time.sleep(0.25)
        if dialog_root is None:
            outcome["noDialog"] = True
            try:
                outcome["controlDump"] = _dump(auto.ControlFromHandle(profile_hwnd), keep=lambda n: len(n) <= 8)
            except Exception:
                pass
            return None
        handle_friend_dialog(dialog_root, dialog_hwnd, req["verifyText"], payload.get("permission") or "chatOnly",
                             outcome)
        if dialog_hwnd != profile_hwnd:
            outcome["dialogClosed"] = ui._wait_gone(dialog_hwnd, FRIEND_DIALOG_CLOSE_WAIT_S)
        else:
            time.sleep(1.0)
            outcome["dialogClosed"] = _find_friend_dialog(auto.ControlFromHandle(profile_hwnd)) is None
        # a hint popup after 确定 (rate warning …) is read and closed, never confirmed
        late = [h for h in ui._weixin_top_windows() if h not in tops_profile and h != dialog_hwnd]
        for hwnd in late:
            joined = " ".join(_texts(auto.ControlFromHandle(hwnd)))
            if any(w in joined for w in RATE_WARNING_WORDS):
                outcome["rateWarning"] = "频繁"
        return None

    stage, error, bad, outcome = _run_in_frame(
        db, report, deadline, chat, body,
        looks_open=lambda title: title is not None and ui.normalize_title(title) == ui.normalize_title(
            target["expectedName"]), hard=hard)
    result.update({"checks": report.checks, "timings": report.info.get("timings"),
                   "dispatchAttempted": bool(outcome.get("dispatchAttempted")), "stage": stage})
    for key in ("controlDump", "unknownControls", "unknownPopup", "rateWarning", "verifyTextReadBack",
                "permissionReadBack", "cleanupReport", "noDialog", "noDialogSendButton", "dialogClosed",
                "submitBudget"):
        if key in outcome:
            result[key] = outcome[key]
    if error:
        result["error"] = error
    refusal = outcome.get("refusal")
    if mode == "execute" and outcome.get("dispatchAttempted"):
        result["snapshot"] = snapshot
        new = _friend_readback(db, snapshot, wait=readback_wait(FRIEND_READBACK_S if (
            outcome.get("noDialogSendButton") or outcome.get("confirmPressed") or outcome.get("noDialog")) else 2.0,
            hard))
        if new.get("verified"):
            result.update(status="verified", verified=True, friendWxid=new["friendWxid"], readback=new,
                          requestSent=True)
        elif outcome.get("confirmPressed") and outcome.get("dialogClosed"):
            result.update(status="requested", requestSent=True, readback=new)
        elif outcome.get("confirmPressed"):
            result.update(status="indeterminate", requestSent=None, readback=new, readbackPending=True)
        elif refusal is not None or outcome.get("noDialog"):
            # cancelled before 确定: nothing was sent unless a friend appeared anyway
            result.update(status="indeterminate" if new.get("newFriends") else "aborted_unsent",
                          requestSent=False if not new.get("newFriends") else None, readback=new)
        else:
            result.update(status="indeterminate", requestSent=None, readback=new, readbackPending=True)
    elif mode == "execute":
        result["status"] = "rejected" if refusal is None or refusal.status == "rejected" else refusal.status
        result["httpStatus"] = refusal.http if refusal is not None else 422
    else:
        result["status"] = "preflight_ok" if stage == "complete" and not bad else (
            "rejected" if not bad else "unsafe_state")
        if result["status"] == "rejected":
            result["httpStatus"] = refusal.http if refusal is not None and refusal.http >= 400 else 422
    if bad:
        result["status"] = "unsafe_state"
        result["unsafeChecks"] = bad
    return result


def _friend_readback(db, snapshot: dict, wait: float = 0.0) -> dict:
    end = time.monotonic() + max(0.0, wait)
    while True:
        out = friend_readback(db, snapshot)
        if out.get("verified") or time.monotonic() >= end:
            return out
        time.sleep(1.0)


def friend_readback(db, snapshot: dict) -> dict:
    """Snapshot diff: friends now minus friends before, nickname equal, unique, v3 match."""
    before = set((snapshot or {}).get("friends") or [])
    rows = contact_rows(db)
    friends = [r for r in rows if int(r.get("local_type") or 0) == 1]
    new = [r for r in friends if r["username"] not in before] if before else []
    nick = (snapshot or {}).get("nickname") or ""
    v3 = (snapshot or {}).get("cardV3") or ""
    named = [r for r in new if str(r.get("nick_name") or "").strip() == nick]
    strong = [r for r in friends if v3 and _v3(r.get("encrypt_username")) == v3]
    out = {"newFriends": len(new), "newWithNickname": len(named), "v3Matches": len(strong)}
    if len(named) == 1 and (not v3 or (len(strong) == 1 and strong[0]["username"] == named[0]["username"])):
        out.update(verified=True, friendWxid=named[0]["username"], verifiedBy="snapshotDiff+encryptUsername")
    elif not before and len(strong) == 1 and str(strong[0].get("nick_name") or "").strip() == nick:
        out.update(verified=True, friendWxid=strong[0]["username"], verifiedBy="encryptUsername")
    else:
        out["verified"] = False
    return out


# ------------------------------------------------------------------ invite flow
def _has_toggle_pattern(control) -> bool:
    try:
        return control.GetTogglePattern() is not None
    except Exception:
        return False


def _picker_controls(picker_root, max_depth: int = 25) -> list:
    """Picker controls except candidate rows and the selected list (and what is inside them)."""
    found = []

    def walk(node, depth):
        if depth > max_depth:
            return
        try:
            children = node.GetChildren()
        except Exception:
            return
        for child in children:
            if _cls(child) == PICKER_ROW_CLASS or _aid(child) == SELECTED_LIST_AID:
                continue
            found.append(child)
            walk(child, depth + 1)

    walk(picker_root, 0)
    return found


def toggle_signature(item: dict) -> list:
    """Identity of one toggle-like control for the baseline comparison."""
    return [str(item.get("type") or ""), str(item.get("class") or "")[:40], str(item.get("aid") or "")[:40],
            str(item.get("name") or "")[:30]]


def baseline_diff(current: list, baseline: list) -> dict:
    """Multiset difference of toggle signatures: what is new now, what is gone since the baseline."""
    cur = sorted(tuple(toggle_signature(x)) for x in current)
    base = sorted(tuple(toggle_signature(x)) for x in baseline)
    added, gone = list(cur), []
    for sig in base:
        if sig in added:
            added.remove(sig)
        else:
            gone.append(sig)
    return {"added": [list(x) for x in added], "gone": [list(x) for x in gone],
            "same": not added and not gone, "current": len(cur), "baseline": len(base)}


def share_history_state(picker_root, baseline=None) -> dict:
    """No option of the picker may be on.

    Every CheckBox / RadioButton and every control exposing a Toggle pattern
    (candidate rows and the selected list excepted), named or not, must read
    back as unticked.  Unreadable or ticked = fail.  A text mentioning chat
    history with no toggle next to it, or any other control type mentioning
    it, counts as an unseen control = fail.
    """
    states = []
    toggles, labels, odd = 0, 0, 0
    for c in _picker_controls(picker_root):
        name = _name(c)
        ctype = _ctype(c)
        mentions = any(w in name for w in SHARE_HISTORY_WORDS)
        toggle_like = ctype in TOGGLE_TYPES or _has_toggle_pattern(c)
        if not toggle_like and not mentions:
            continue
        item = {"type": ctype, "class": _cls(c)[:40], "aid": _aid(c)[:40], "name": name[:30]}
        if toggle_like:
            toggles += 1
            item["checked"] = _toggle_state(c)
        elif ctype == "TextControl":
            labels += 1
            item["label"] = True
        else:
            odd += 1
            item["unknown"] = True
        states.append(item)
    toggle_states = [x["checked"] for x in states if "checked" in x]
    reason = None
    if any(v is True for v in toggle_states):
        reason = "an option in the picker is ticked (share chat history or unknown)"
    elif any(v is None for v in toggle_states):
        reason = "an option in the picker has no readable state (unseen control)"
    elif odd:
        reason = "a control mentioning chat history is not a toggle (unseen control)"
    elif labels and not toggles:
        reason = "chat history is mentioned but no toggle was found (unseen control)"
    found = sum(1 for x in states if any(w in x["name"] for w in SHARE_HISTORY_WORDS))
    out = {"found": found, "toggles": toggles, "states": states[:40]}
    if baseline is not None:
        diff = baseline_diff([x for x in states if "checked" in x], list(baseline.get("toggles") or []))
        out["baselineDiff"] = diff
        if reason is None and not diff["same"]:
            reason = (f"the picker's options differ from the recorded baseline ({len(diff['added'])} added, "
                      f"{len(diff['gone'])} gone; {diff['current']} now, {diff['baseline']} in the baseline)")
    out.update(ok=reason is None, reason=reason)
    return out


def _row_key(row):
    return (_runtime(row), tuple(_rect(row) or ()), _name(row))


def _candidate_rows(picker) -> list:
    return [c for c in _ui()._find_all(picker, lambda c: _cls(c) == PICKER_ROW_CLASS, max_depth=30, skip_aids=())]


def stable_candidate(picker, expected_name: str, timeout: float = CANDIDATE_TIMEOUT_S,
                     gap: float = CANDIDATE_STABLE_GAP_S):
    """The single row named ``expected_name`` once two polls >= ``gap`` s apart showed the
    same row and the same whole result list; UiStepError otherwise (ambiguous, missing, moving)."""
    ui = _ui()
    end = time.monotonic() + timeout
    last = None
    seen_many = False
    while True:
        rows = _candidate_rows(picker)
        matches = [r for r in rows if _name(r) == expected_name]
        listing = tuple(_row_key(r) for r in rows)
        now = time.monotonic()
        if len(matches) > 1:
            seen_many = True
        if len(matches) == 1:
            key = _row_key(matches[0])
            if last is not None and last[0] == key and last[1] == listing and now - last[2] >= gap:
                return matches[0]
            if last is None or last[0] != key or last[1] != listing:
                last = (key, listing, now)
        else:
            last = None
        if now >= end:
            if seen_many:
                raise ui.UiStepError(f"more than one picker row is named {expected_name!r}", "candidate")
            raise ui.UiStepError(f"no stable single picker row named {expected_name!r}", "candidate")
        time.sleep(0.2)


def selected_names(picker):
    """Display names in the picker's selected list (sp_choice_contact_list children); None if unreadable."""
    lists = _ui()._find_all(picker, lambda c: _aid(c) == SELECTED_LIST_AID, max_depth=30, skip_aids=())
    if len(lists) != 1:
        return None
    names = []
    try:
        children = lists[0].GetChildren()
    except Exception:
        return None
    for child in children:
        name = _name(child).strip()
        if not name:
            inner = [_name(c).strip() for c in _all(child, max_depth=6, skip=()) if _name(c).strip()]
            if not inner:
                return None
            name = inner[0]
        names.append(name)
    return names


def check_selection(picker, expected: list, count_expected: int) -> dict:
    """The selected list must name exactly ``expected`` (as a multiset) and the count must agree."""
    names = selected_names(picker)
    count = _bw()._group_selected_count(picker)
    ok = names is not None and sorted(names) == sorted(expected) and count == count_expected
    return {"ok": ok, "names": names, "count": count, "expected": sorted(expected)}


def row_ticked(row):
    """Ticked state of a candidate row: the row's own pattern, else its single check box; None if unreadable."""
    state = _toggle_state(row)
    if state is not None:
        return state
    boxes = [c for c in _all(row, max_depth=6, skip=()) if _ctype(c) in TOGGLE_TYPES or _has_toggle_pattern(c)]
    if len(boxes) != 1:
        return None
    return _toggle_state(boxes[0])


def tick_member(picker, picker_hwnd: int, member: dict, ticked_before: list, mode: str) -> dict:
    """Search, find the stable single row, and (execute) tick it with a full read-back.

    Read-back after the click: the same row (same id and place) reads ticked, the
    count went up by one and the selected list names exactly the members so far.
    Any mismatch raises UiStepError; the caller's cleanup cancels the picker, so
    完成 is never pressed after a wrong or unproven tick."""
    ui, bw = _ui(), _bw()
    name = member["expectedName"]
    bw._group_picker_search(picker, name)
    row = stable_candidate(picker, name)
    state = row_ticked(row)
    if state is True:
        raise ui.UiStepError("the candidate is already ticked", "candidate_state")
    if state is None:
        raise ui.UiStepError("the candidate's ticked state is unreadable; a tick could not be proven",
                             "candidate_state")
    try:
        enabled = bool(row.IsEnabled)
    except Exception:
        enabled = False
    if not enabled:
        raise ui.UiStepError("the candidate row is disabled (already in the group?)", "candidate_state")
    info = {"row": "stable single row, enabled, unticked"}
    if mode != "execute":
        return info
    key = _row_key(row)
    _click(picker_hwnd, row, "picker:candidate")
    end = time.monotonic() + SELECT_READBACK_S
    want = ticked_before + [name]
    while True:
        moved = _row_key(row) != key
        ticked = row_ticked(row)
        sel = check_selection(picker, want, INVITE_BASELINE_SELECTED + len(want))
        if not moved and ticked is True and sel["ok"]:
            info.update(rowTicked=True, selected=sel["names"])
            return info
        if time.monotonic() >= end:
            info.update(rowMoved=moved, rowTicked=ticked, selection=sel)
            if moved or ticked is not True:
                raise ui.UiStepError("the clicked row did not read back ticked in place (list moved?)",
                                     "selection_readback")
            raise ui.UiStepError("the selected list does not name exactly the members ticked so far",
                                 "selection_names")
        time.sleep(0.2)


def confirm_ready(picker, expected_names: list, outcome: dict, baseline=None):
    """Last checks before 完成: the selected list names exactly ``expected_names`` and every
    option is unticked; returns the 完成 button, else UiStepError (cleanup cancels the picker)."""
    ui = _ui()
    final = check_selection(picker, list(expected_names), INVITE_BASELINE_SELECTED + len(expected_names))
    outcome["selectionBeforeConfirm"] = final
    if not final["ok"]:
        raise ui.UiStepError("the selected list is not exactly the requested members; 完成 not pressed",
                             "selection_names")
    share = share_history_state(picker, baseline)
    outcome["shareHistoryBeforeConfirm"] = share
    if not share["ok"]:
        raise ui.UiStepError(share["reason"], "share_history")
    return _picker_confirm_button(picker)


def invite_cleanup(frame, state: dict, nav: dict, bnav: dict, hard=None) -> dict:
    """Invite flow cleanup: windows of ours, the picker (取消), the chat-info panel, the fold."""
    ui, bw = _ui(), _bw()
    rep = cleanup_new_windows(state["tops"], skip=(state["picker"],) if state["picker"] else ())
    if state["picker"]:
        rep["pickerClosed"] = _picker_cancel(state["picker"])
    if state["panel"]:
        button = ui._chat_info_button(frame.window)
        if button is not None:
            _click(frame.hwnd, button, "cleanup:chat info toggle")
            time.sleep(PANEL_TOGGLE_S / 2)
        rep["panelToggled"] = True
    try:
        rep["foldRestored"] = fold_back(bw, frame.window, frame.driver, nav, bnav, {}, hard)
    except Exception as exc:
        rep["foldError"] = f"{type(exc).__name__}"
    return rep


def _panel_identity(window, panel_before: set, expected_name: str, expected_count: int) -> dict:
    """Group name and member count shown by the chat-info panel (controls new since it opened)."""
    fresh = [c for c in _all(window, max_depth=40) if _runtime(c) not in panel_before]
    names = [_name(c) for c in fresh]
    counts = []
    for n in names:
        m = GROUP_COUNT_RE.match(n.strip())
        if m:
            counts.append(int(m.group(1) or m.group(2)))
    return {"nameShown": expected_name in names, "counts": counts,
            "countOk": counts.count(expected_count) >= 1 and len(set(counts)) == 1,
            "fresh": fresh}


def _runtime(control):
    try:
        return tuple(control.GetRuntimeId())
    except Exception:
        return id(control)


def _picker_confirm_button(picker_root):
    found = [c for c in _all(picker_root, max_depth=25)
             if (_aid(c) == "confirm_btn" or (_name(c) in PICKER_CONFIRM_NAMES and "Button" in (_cls(c) + _ctype(c))))
             and _name(c) != "创建新群"]
    if len(found) != 1:
        raise _ui().UiStepError(f"{len(found)} 完成 buttons in the picker", "picker_confirm")
    return found[0]


def _picker_cancel(picker_hwnd: int) -> bool:
    import uiautomation as auto
    ui = _ui()
    if not ui._visible(picker_hwnd):
        return True
    try:
        root = auto.ControlFromHandle(picker_hwnd)
        cancel = [c for c in _all(root, max_depth=25) if _aid(c) == "cancel_btn"
                  or (_ctype(c) == "ButtonControl" and _name(c) in CANCEL_NAMES)]
        if cancel:
            _click(picker_hwnd, cancel[0], "cleanup:picker cancel")
            if ui._wait_gone(picker_hwnd, 3.0):
                return True
    except Exception:
        pass
    return _post_close(picker_hwnd)


def classify_popup(texts: list) -> str:
    joined = " ".join(texts)
    if any(w in joined for w in OWNER_APPROVAL_WORDS):
        return "needsOwnerApproval"
    if any(w in joined for w in INVITE_CONSENT_WORDS):
        return "inviteRequiresConsent"
    return "unknown"


def invite_flow(db, payload: dict) -> dict:
    import uiautomation as auto
    ui, bw = _ui(), _bw()
    req = payload["request"]
    mode = payload["mode"]
    gid = req["groupId"]
    report = ui._PreflightReport("groupInvite")
    result = {"mode": mode, "dispatchAttempted": False, "inviteSubmitted": False, "verified": False}
    try:
        if mode == "execute":
            check = social_command_check(db, "groupInvite", req, payload["commandSeq"],
                                         int(payload.get("commandMaxAgeSeconds") or 600))
            if not check.get("ok"):
                raise Refusal(403, "user_command", "execute runs only on your own /拉群 command: "
                              + str(check.get("reason")))
            result["commandCheck"] = {"ok": True, "ageSeconds": check.get("ageSeconds")}
        _guard_common(db, payload, "groupInvite", gid)
        baseline = picker_baseline_guard(payload)
        result["pickerBaseline"] = {"weixinBuild": baseline.get("weixinBuild"),
                                    "toggles": len(baseline.get("toggles") or [])}
        plan = plan_invite(db, req, payload.get("limits"))
        if plan.get("refused"):
            raise Refusal(422, "plan", plan["refused"])
        if plan.get("alreadyDone"):
            return dict(result, status="verified" if mode == "execute" else "preflight_ok", verified=True,
                        alreadyMembers=True, stage="already_members")
        unread = plan["group"].get("unread")
        if not isinstance(unread, int) or (unread and not req.get("allowMarkRead")):
            raise Refusal(409, "unread", f"the group has unread messages or no session row ({unread}); "
                          "pass allowMarkRead=true to let opening it mark them read")
        target = dict(bw.resolve_send_target(db, gid))
        if not target.get("isGroup") or target.get("identityConflict"):
            raise Refusal(422, "target_identity", "the group identity is ambiguous")
        bw._group_identity_names(target)
    except Refusal as exc:
        return dict(result, status=exc.status, stage=exc.stage, error=str(exc), httpStatus=exc.http, **exc.extra)
    to_add = [m for m in req["members"] if m["username"] in plan["toAdd"]]
    deadline = worker_deadline(payload)
    hard = hard_deadline(payload)
    snapshot = group_snapshot(db, gid)
    snapshot["baselineSeq"] = latest_seq(db, gid)
    snapshot["toAdd"] = [m["username"] for m in to_add]
    snapshot["groupId"] = gid
    expected_count = len(snapshot["members"])

    def body(frame, outcome):
        nav, bnav = {"list": None, "state": {}}, {}
        state = {"panel": False, "picker": 0, "tops": set(ui._weixin_top_windows())}

        def cleanup():
            return invite_cleanup(frame, state, nav, bnav, hard)
        outcome["cleanup"] = cleanup
        frame.step("navigate")
        frame.extra["chatNavigationRequired"] = ui._open_group_verified(
            bw, db, frame.driver, frame.window, gid, target, nav, bnav, budget=frame.seek_budget())
        ci = frame.driver._chat_input(frame.window)
        if ci is None or not bw._group_target_matches(bw._chat_input_title(ci.Name), target):
            raise ui.UiStepError("open chat is not the exact group", "target_verify")
        report.check("groupOpened", True, "the group chat is open")
        frame.step("chat_info")
        before = {_runtime(c) for c in _all(frame.window, max_depth=40)}
        button = ui._chat_info_button(frame.window)
        if button is None:
            raise ui.UiStepError("聊天信息 button not found", "chat_info")
        _click(frame.hwnd, button, "chat info")
        state["panel"] = True
        time.sleep(1.0)
        ident = _panel_identity(frame.window, before, req["expectedGroupName"], expected_count)
        outcome["panel"] = {"nameShown": ident["nameShown"], "counts": ident["counts"]}
        if not (ident["nameShown"] and ident["countOk"]):
            outcome["panelDump"] = [[_ctype(c), _cls(c), _aid(c), _name(c)[:12] if GROUP_COUNT_RE.match(
                _name(c).strip()) or _name(c) in ADD_MEMBER_NAMES or _name(c) == req["expectedGroupName"]
                else f"<{len(_name(c))}>"] for c in ident["fresh"][:80]]
            raise ui.UiStepError("the chat-info panel does not show this group's name and member count",
                                 "panel_mismatch")
        report.check("panelIdentity", True, f"name and {expected_count} members shown")
        adds = [c for c in ident["fresh"] if _name(c) in ADD_MEMBER_NAMES]
        if len(adds) != 1:
            raise ui.UiStepError(f"{len(adds)} 添加 cells in the panel", "add_cell")
        frame.step("open_picker")
        tops = set(ui._weixin_top_windows())
        _click(frame.hwnd, adds[0], "panel:添加")
        pickers = ui._wait_new_top(tops, 5.0, accept=lambda r: _cls(r) == GROUP_PICKER_CLASS)
        if pickers:
            state["picker"] = pickers[0]
        if len(pickers) != 1:
            raise ui.UiStepError(f"expected one member picker, found {len(pickers)}", "wrong_picker")
        picker = auto.ControlFromHandle(pickers[0])
        outcome["pickerName"] = _name(picker)
        if _name(picker) == CREATE_GROUP_PICKER_NAME:
            raise ui.UiStepError("the picker is 微信发起群聊 (would create a new group)", "wrong_picker")
        count = bw._group_selected_count(picker)
        outcome["baselineSelected"] = count
        if count != INVITE_BASELINE_SELECTED:
            raise ui.UiStepError(f"picker selected count {count} is not the baseline {INVITE_BASELINE_SELECTED}",
                                 "selection_baseline")
        base = check_selection(picker, [], INVITE_BASELINE_SELECTED)
        outcome["baselineSelection"] = base
        if not base["ok"]:
            raise ui.UiStepError("the picker's selected list is not readable as empty", "selection_baseline")
        share = share_history_state(picker, baseline)
        outcome["shareHistory"] = share
        if not share["ok"]:
            raise ui.UiStepError(share["reason"], "share_history")
        report.check("shareHistory", True, f"{share['toggles']} option(s) in the picker, all unticked, "
                     "same set as the baseline")
        if mode == "execute":
            try:
                outcome["submitBudget"] = submit_gate("groupInvite", hard)
            except Refusal as exc:
                outcome["submitBudget"] = exc.extra.get("submitBudget")
                raise
        ticked = []
        outcome["ticks"] = []
        for index, member in enumerate(to_add):
            frame.step("candidate")
            outcome["ticks"].append(tick_member(picker, state["picker"], member, list(ticked), mode))
            if mode == "execute":
                ticked.append(member["expectedName"])
            report.check(f"candidate{index + 1}", True, "exactly one stable, enabled, unticked row"
                         + (", ticked and read back" if mode == "execute" else ""))
        if mode != "execute":
            outcome["submitBudget"] = submit_point_view("groupInvite", payload)
            return None
        frame.step("confirm")
        try:
            outcome["submitBudget"] = submit_gate("groupInvite", hard)
        except Refusal as exc:
            outcome["submitBudget"] = exc.extra.get("submitBudget")
            raise
        confirm = confirm_ready(picker, [m["expectedName"] for m in to_add], outcome, baseline)
        tops = set(ui._weixin_top_windows())
        outcome["dispatchAttempted"] = True
        _click(state["picker"], confirm, "picker:完成")
        end = time.monotonic() + INVITE_POPUP_WAIT_S
        while time.monotonic() < end:
            fresh = [h for h in ui._weixin_top_windows() if h not in tops and h != state["picker"]]
            if fresh:
                texts = []
                for hwnd in fresh:
                    texts += _texts(auto.ControlFromHandle(hwnd))
                kind = classify_popup(texts)
                outcome["popup"] = kind
                outcome["popupDump"] = [t[:20] for t in texts[:30]]
                if any(w in " ".join(texts) for w in SHARE_HISTORY_WORDS):
                    outcome["popup"] = kind = "unknown"
                return kind
            if not ui._visible(state["picker"]):
                state["picker"] = 0
                outcome["pickerClosed"] = True
                return None
            time.sleep(0.25)
        outcome["pickerStillOpen"] = True
        return "picker_still_open"

    stage, error, bad, outcome = _run_in_frame(
        db, report, deadline, gid, body,
        looks_open=lambda title: title is not None and bw._group_target_matches(title, target), hard=hard)
    result.update({"checks": report.checks, "timings": report.info.get("timings"),
                   "dispatchAttempted": bool(outcome.get("dispatchAttempted")), "stage": stage})
    for key in ("panel", "panelDump", "pickerName", "baselineSelected", "baselineSelection", "shareHistory",
                "shareHistoryBeforeConfirm", "ticks", "selectionBeforeConfirm", "submitBudget",
                "popup", "popupDump", "cleanupReport", "pickerClosed", "pickerStillOpen"):
        if key in outcome:
            result[key] = outcome[key]
    if error:
        result["error"] = error
    if mode == "execute" and outcome.get("dispatchAttempted"):
        result["snapshot"] = snapshot
        rb = _invite_readback(db, snapshot, wait=readback_wait(
            INVITE_READBACK_S if outcome.get("pickerClosed") else 3.0, hard))
        result["readback"] = rb
        result.update(invite_submitted_status(outcome.get("popup"), rb))
    elif mode == "execute":
        refusal = outcome.get("refusal")
        if refusal is not None and refusal.status == "aborted_unsent":
            result.update(status="aborted_unsent", inviteSubmitted=False)
        else:
            result["status"] = "rejected"
            result["httpStatus"] = 422
    else:
        result["status"] = "preflight_ok" if stage == "complete" and not bad else "rejected"
        if result["status"] == "rejected":
            result["httpStatus"] = 422
    if bad:
        result["status"] = "unsafe_state"
        result["unsafeChecks"] = bad
    return result


def invite_submitted_status(popup, rb: dict) -> dict:
    """Outcome once 完成 has been pressed.

    Only a popup the code recognises (owner approval, consent card not yet
    sent) with no change read back means nothing went out.  Anything else,
    including an unrecognised popup and a popup mentioning chat history (forced
    to "unknown"), is indeterminate: the object claims stay blocking and the
    GET readback finishes the job.  Never aborted_unsent after 完成.
    """
    if rb.get("verified"):
        return {"status": "verified", "verified": True, "added": rb.get("added"), "inviteSubmitted": True}
    if popup in INVITE_RECOGNISED_POPUPS and not rb.get("changed"):
        return {"status": popup, "inviteSubmitted": False}
    return {"status": "indeterminate", "inviteSubmitted": None, "readbackPending": True,
            "popupUnrecognised": popup not in (None, "picker_still_open") + INVITE_RECOGNISED_POPUPS}


def _invite_readback(db, snapshot: dict, wait: float = 0.0) -> dict:
    end = time.monotonic() + max(0.0, wait)
    while True:
        out = invite_readback(db, snapshot)
        if out.get("verified") or time.monotonic() >= end:
            return out
        time.sleep(1.0)


INVITE_TEMPLATE_RE = re.compile(r"<template><!\[CDATA\[(.*?)\]\]></template>", re.S)
NAMES_LINK_RE = re.compile(r'<link name="names"[^>]*>(.*?)</link>', re.S)
MEMBER_USER_RE = re.compile(r"<username><!\[CDATA\[(.*?)\]\]></username>", re.S)


def parse_invite_sysmsg(text: str) -> dict | None:
    """typeCode 10000 sysmsgtemplate: {'template', 'byMe', 'names': [wxid…]} or None."""
    if "sysmsgtemplate" not in text:
        return None
    match = INVITE_TEMPLATE_RE.search(text)
    template = match.group(1) if match else ""
    if not ("invited" in template or "邀请" in template):
        return None
    link = NAMES_LINK_RE.search(text)
    names = MEMBER_USER_RE.findall(link.group(1)) if link else []
    by_me = template.startswith("You ") or template.startswith("你邀请") or template.startswith("你 ")
    return {"template": template, "byMe": by_me, "names": names}


def invite_readback(db, snapshot: dict) -> dict:
    """Members in chatroom_member (main), no new group (main), invite sysmsg (auxiliary)."""
    gid = None
    snap_rooms = set(snapshot.get("rooms") or [])
    wanted = list(snapshot.get("toAdd") or [])
    gid = snapshot.get("groupId")
    now = group_snapshot(db, gid) if gid else {"rooms": [], "members": []}
    added = [u for u in wanted if u in now["members"]]
    new_rooms = sorted(set(now["rooms"]) - snap_rooms)
    sys_names = []
    reads = _reads()
    try:
        with reads.Shards(db, reads.self_username(db)) as shards:
            for rel, conn, self_id, table in shards.holding(gid):
                for row in conn.execute(f'SELECT message_content FROM "{table}" WHERE local_type=10000 '
                                        "AND sort_seq > ?", (int(snapshot.get("baselineSeq") or 0),)):
                    parsed = parse_invite_sysmsg(reads.decode_text(row[0]))
                    if parsed:
                        sys_names += parsed["names"]
    except Exception:
        pass
    sysmsg_ok = all(u in sys_names for u in wanted)
    changed = bool(added) or bool(set(now["members"]) - set(snapshot.get("members") or []))
    verified = bool(wanted) and len(added) == len(wanted) and not new_rooms
    return {"verified": verified, "added": added, "missing": [u for u in wanted if u not in added],
            "newGroups": len(new_rooms), "inviteSysmsg": sysmsg_ok, "changed": changed,
            "verifiedBy": "chatroom_member+noNewGroup" + ("+sysmsg" if sysmsg_ok else "")}


# ------------------------------------------------------------------ cleanup after a killed worker
def cleanup_leftovers(db, payload: dict) -> dict:
    """Press 取消/关闭 (or WM_CLOSE) on social popups left by a killed worker; never the main window."""
    import uiautomation as auto
    ui = _ui()
    out = {"closed": [], "kept": 0}
    try:
        driver, window = ui._attach(_bw())
        main = int(window.NativeWindowHandle)
    except Exception as exc:
        return {"ok": False, "error": f"attach failed: {type(exc).__name__}"}
    ui._ESC_FORBIDDEN.add(main)
    try:
        for hwnd in ui._weixin_top_windows():
            if hwnd == main:
                continue
            try:
                ours = ours_kind(auto.ControlFromHandle(hwnd)) is not None
            except Exception:
                ours = False
            if ours:
                out["closed"].append(_press_cancel_or_close(hwnd))
            else:
                out["kept"] += 1
    finally:
        ui._ESC_FORBIDDEN.discard(main)
    out["ok"] = all(item.get("closed") for item in out["closed"])
    return out


# ------------------------------------------------------------------ read-only probes
def probe(db, payload: dict) -> dict:
    """Read-only UI probes: ``card`` (message row of a card) or ``invite_picker``
    (chat-info panel + 添加 picker of a group, then 取消).  No submit button."""
    import uiautomation as auto
    ui, bw = _ui(), _bw()
    what = payload.get("what")
    report = ui._PreflightReport("socialProbe")
    deadline = time.monotonic() + float(payload.get("stepBudgetSeconds") or 70)
    hard = deadline + WORKER_CLEANUP_RESERVE_S
    target_id = payload.get("groupId") or payload.get("chatId")
    blocked = bw._writes_block_reason("socialProbe", target_id)
    if blocked:
        return {"ok": False, "stage": "writes_paused", "error": blocked}
    if (bw.RUNTIME_HOME / "state" / "SOCIAL_UNSAFE").exists():
        return {"ok": False, "stage": "social_unsafe", "error": "state/SOCIAL_UNSAFE is set"}
    if payload.get("ownerWxid") and _reads().self_username(db) != payload["ownerWxid"]:
        return {"ok": False, "stage": "own_account", "error": "the logged-in account is not the owner's"}
    if owner_idle_seconds() is not None and owner_idle_seconds() < float(payload.get("ownerIdleSeconds") or 300):
        return {"ok": False, "stage": "owner_active", "idle": owner_idle_seconds()}
    if what == "card":
        chat, nickname = payload["chatId"], payload["nickname"]
        unread = session_unread(db, chat)
        if not isinstance(unread, int) or unread:
            return {"ok": False, "stage": "unread", "unread": str(unread)}
        target = dict(bw.resolve_send_target(db, chat))

        def body(frame, outcome):
            bw._open_chat_window_message(frame.driver, frame.window, target)
            frame.extra["chatNavigationRequired"] = True
            lists = ui._find_all(frame.window, lambda c: _aid(c) == "chat_message_list", max_depth=40, skip_aids=())
            outcome["lists"] = len(lists)
            if len(lists) != 1:
                return "message_list"
            rows = lists[0].GetChildren()
            outcome["rowCount"] = len(rows)
            dump = []
            for row in rows[-3:]:
                keep = lambda n: (nickname in n) or len(n) <= 6  # noqa: E731
                dump.append({"row": [_ctype(row), _cls(row), _aid(row),
                                     _name(row)[:40] if keep(_name(row)) else f"<{len(_name(row))}>", _rect(row)],
                             "children": [[_ctype(c), _cls(c), _aid(c),
                                           _name(c)[:40] if keep(_name(c)) else f"<{len(_name(c))}>", _rect(c)]
                                          for c in _all(row, max_depth=10, skip=())][:40]})
            outcome["rows"] = dump
            try:
                _, row = _card_row(frame.window, nickname)
                bubble = card_click_target(row, nickname)
                outcome["wouldClick"] = [_ctype(bubble), _cls(bubble), _name(bubble)[:40], _rect(bubble)]
            except Exception as exc:
                outcome["wouldClickError"] = str(exc)[:200]
            return None
        stage, error, bad, outcome = _run_in_frame(db, report, deadline, chat, body, hard=hard)
        return {"ok": stage == "complete" and not bad, "stage": stage, "error": error, "unsafeChecks": bad,
                "checks": report.checks, **{k: v for k, v in outcome.items() if k != "cleanup"}}
    if what == "invite_picker":
        gid = payload["groupId"]
        unread = session_unread(db, gid)
        if not isinstance(unread, int) or unread:
            return {"ok": False, "stage": "unread", "unread": str(unread)}
        target = dict(bw.resolve_send_target(db, gid))
        bw._group_identity_names(target)
        expected_name = display_name({r["username"]: r for r in contact_rows(db)}[gid])
        members = len(group_snapshot(db, gid)["members"])

        def body(frame, outcome):
            nav, bnav = {"list": None, "state": {}}, {}
            state = {"panel": False, "picker": 0}

            def cleanup():
                rep = {}
                if state["picker"]:
                    rep["pickerClosed"] = _picker_cancel(state["picker"])
                if state["panel"]:
                    button = ui._chat_info_button(frame.window)
                    if button is not None:
                        _click(frame.hwnd, button, "cleanup:chat info toggle")
                        time.sleep(0.5)
                try:
                    rep["foldRestored"] = fold_back(bw, frame.window, frame.driver, nav, bnav, {}, hard)
                except Exception as exc:
                    rep["foldError"] = type(exc).__name__
                return rep
            outcome["cleanup"] = cleanup
            # read-only probe: a folded group may need a longer session-list seek than a write gets
            seek = max(1.0, min(float(payload.get("seekBudgetSeconds") or frame.seek_budget()),
                                deadline - time.monotonic()))
            outcome["seekBudget"] = round(seek, 1)
            frame.extra["chatNavigationRequired"] = ui._open_group_verified(
                bw, db, frame.driver, frame.window, gid, target, nav, bnav, budget=seek)
            before = {_runtime(c) for c in _all(frame.window, max_depth=40)}
            button = ui._chat_info_button(frame.window)
            if button is None:
                return "chat_info"
            _click(frame.hwnd, button, "chat info")
            state["panel"] = True
            time.sleep(1.2)
            ident = _panel_identity(frame.window, before, expected_name, members)
            outcome["panel"] = {"nameShown": ident["nameShown"], "counts": ident["counts"], "expected": members}
            outcome["panelDump"] = [[_ctype(c), _cls(c), _aid(c),
                                     _name(c)[:16] if (GROUP_COUNT_RE.match(_name(c).strip()) or _name(c) in
                                                       ADD_MEMBER_NAMES or _name(c) == expected_name
                                                       or len(_name(c)) <= 4) else f"<{len(_name(c))}>", _rect(c)]
                                    for c in ident["fresh"][:150]]
            adds = [c for c in ident["fresh"] if _name(c) in ADD_MEMBER_NAMES]
            outcome["addCells"] = len(adds)
            if len(adds) != 1:
                return "add_cell"
            tops = set(ui._weixin_top_windows())
            _click(frame.hwnd, adds[0], "panel:添加 (probe)")
            pickers = ui._wait_new_top(tops, 5.0)
            outcome["newTops"] = len(pickers)
            if pickers:
                state["picker"] = pickers[0]
                picker = auto.ControlFromHandle(pickers[0])
                lists = ui._find_all(picker, lambda c: _aid(c) == SELECTED_LIST_AID, max_depth=30, skip_aids=())
                outcome["picker"] = {"class": _cls(picker), "name": _name(picker),
                                     "selected": bw._group_selected_count(picker),
                                     "selectedNames": selected_names(picker),
                                     "selectedList": [[_ctype(c), _cls(c), _aid(c), f"<{len(_name(c))}>"]
                                                      for c in (_all(lists[0], max_depth=6, skip=())
                                                                if len(lists) == 1 else [])][:20],
                                     "candidateRows": len(_candidate_rows(picker)),
                                     "shareHistory": share_history_state(picker)}
                if outcome["picker"]["selected"] == INVITE_BASELINE_SELECTED:
                    outcome["baseline"] = write_picker_baseline(bw.RUNTIME_HOME, picker,
                                                                outcome["picker"]["shareHistory"], gid)
                else:
                    outcome["baseline"] = {"written": False, "reason": "the picker's selected list is not empty"}
                outcome["toggleDump"] = [[_ctype(c), _cls(c), _aid(c), _name(c)[:24], _toggle_state(c), _rect(c)]
                                         for c in _picker_controls(picker)
                                         if _ctype(c) in TOGGLE_TYPES or _has_toggle_pattern(c)
                                         or any(w in _name(c) for w in SHARE_HISTORY_WORDS)][:40]
                outcome["pickerDump"] = [[_ctype(c), _cls(c), _aid(c),
                                          _name(c)[:16] if len(_name(c)) <= 8 or any(
                                              w in _name(c) for w in SHARE_HISTORY_WORDS) else f"<{len(_name(c))}>"]
                                         for c in _all(picker, max_depth=12)
                                         if _cls(c) != "mmui::SearchContactCellView"][:120]
            return None
        stage, error, bad, outcome = _run_in_frame(db, report, deadline, gid, body, hard=hard)
        return {"ok": stage == "complete" and not bad, "stage": stage, "error": error, "unsafeChecks": bad,
                "checks": report.checks, "clicks": CLICKS,
                **{k: v for k, v in outcome.items() if k != "cleanup"}}
    raise ValueError("what must be card or invite_picker")


# ------------------------------------------------------------------ entry
def run(db, operation: str, payload: dict):
    if operation not in SOCIAL_OPERATIONS:
        raise ValueError(f"unknown social operation {operation}")
    kind = payload.get("kind")
    if operation == "social_plan":
        req = payload["request"]
        return plan_friend(db, req) if kind == "friendAdd" else plan_invite(db, req, payload.get("limits"))
    if operation in ("social_preflight", "social_execute"):
        payload = dict(payload, mode="execute" if operation == "social_execute" else "preflight")
        return friend_flow(db, payload) if kind == "friendAdd" else invite_flow(db, payload)
    if operation == "social_readback":
        snapshot = dict(payload.get("snapshot") or {})
        if kind == "friendAdd":
            return friend_readback(db, snapshot)
        snapshot.setdefault("groupId", (payload.get("request") or {}).get("groupId"))
        return invite_readback(db, snapshot)
    if operation == "social_cleanup":
        return cleanup_leftovers(db, payload)
    return probe(db, payload)
