"""凭证刷新保护：同 RT 单飞 + 60s 宽限 + 轮换必落库 + 未决防重放。

为什么要有这一层
================
``converter.CredentialManager._refresh()`` 在 DB 模式（``path is None``）下只更新
内存 ``_cached``，落库完全靠调用方 ``updated_json()`` + commit。于是任何
「建会话 → 调接口 → 中途抛异常 / 提前返回」的路径都会把上游轮换出来的新
refreshToken 扔掉，库里留着**已被消费**的旧 RT；下一次刷新（保活或对话）就撞
``invalid_grant: refresh token revoked``，整条 RT 链作废、账号从此恒 401 ——
这是「老是退登」的直接成因。

所以落库不能指望调用方，必须在刷新发出请求的那一刻自己完成。做法是把守卫挂到
``CredentialManager`` 的刷新钩子上（``install()``），一次覆盖全部建会话的调用点：

* ``before``        —— 未决防重放拦截 / 60s 宽限复用 / 同 (uid, RT) 单飞；
* ``after_success`` —— CAS 落库（``uid + 旧 refreshToken`` 匹配才写），
                       写不进去说明别的写者已经换新，绝不覆盖；
* ``after_failure`` —— 请求已发出但结果未知（读超时 / 连接重置 / 5xx / 空响应）
                       时，把「这枚 RT 可能已被上游消费」记进 ``system_settings``，
                       24h 内不许拿同一枚去重放。只有应用层明确拒绝
                       （revoked / invalid_grant / expired / 12153）才当死号。

对齐 MiraiHub ``admin/accounts/credential_refresh.py``；这里按本仓结构改写：
本仓只有一个进程、凭证会话是 ``converter.CredentialManager`` 而不是
``AccountSession`` 一族，因此守卫挂在管理器上而不是逐个调用点包 ``bind_persist``。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time

_logger = logging.getLogger(__name__)

#: 刷新成功后结果的复用窗口：拿着同一枚 RT 的后来者在这段时间内直接复用结果，
#: 不再向上游花第二枚（RT 是一次性轮换的，多花一枚就是多一次重放风险）。
REFRESH_GRACE_SECONDS = 60.0

#: 在途单飞的等待上限。超过按未决处理（宁可晚一轮再判，也不误杀）。
REFRESH_WAIT_SECONDS = 45.0

#: ``_RENEWED`` 超过该条数时清理过期项，防止长期运行累积。
_RENEWED_MAX = 256

#: 「刷新已发出但结果未知」的落盘键前缀（``system_settings`` 里一件一账号）。
#:
#: 为什么必须落盘：refreshToken 一次性轮换。请求发出去了、响应丢了，上游很可能
#: 已经消费了这枚 RT；此时再拿同一枚去刷，上游会当成「旧令牌重放」，直接吊销整条
#: RT 链（``invalid_grant: refresh token revoked``）。进程内存记不住重启，所以要进库。
UNCERTAIN_KEY_PREFIX = "refresh:uncertain:"
#: 未知结果的有效保护期（秒）。超过就允许再试：真实 RT 有 60 天窗口，24 小时后
#: 仍没有明确结论，继续挡只会把一个能自愈的号长期冻住。
UNCERTAIN_TTL_SECONDS = 24 * 3600

#: 只有这些「死法」是应用层明确拒绝 —— OAuth 语义上的终态。
TERMINAL_KINDS = ("revoked", "expired", "invalid_grant", "12153")

#: 「请求根本没发出去」的指纹。只有这些可以安全重试（RT 一定没被消费）。
#: 口径是**保守**的：认不出来的一律按「已发出」处理。
_PRESEND_MARKERS = (
    "connecterror", "connecttimeout", "connect timed out", "connection refused",
    "no route to host", "getaddrinfo", "name or service not known",
    "nodename nor servname", "tunnel connection failed", "proxy error",
    "certificate verify failed", "sslerror", "ssl error",
    "all connection attempts failed",
)


class RefreshBlocked(RuntimeError):
    """本轮不允许向上游发刷新请求（未决保护 / 在途等待超时）——按未决处理，不罚号。"""


# ---------------------------------------------------------------------------
# 凭证解析（纯读，不建会话）
# ---------------------------------------------------------------------------

def _doc(auth_json: str) -> dict:
    try:
        doc = json.loads(auth_json or "{}")
    except (TypeError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _auth_of(doc: dict) -> dict:
    auth = doc.get("auth")
    return auth if isinstance(auth, dict) else doc


def _refresh_token_of(auth_json: str) -> str:
    return str(_auth_of(_doc(auth_json)).get("refreshToken") or "").strip()


def _rt_digest(rt: str) -> str:
    """RT 的短摘要（只用来比对，**不落明文**）。"""
    return hashlib.sha256(str(rt or "").encode("utf-8")).hexdigest()[:32]


def sent_before_failure(error: str) -> bool:
    """这次刷新失败时，请求**是否已经发出**？

    只有「连接都没建立起来」的失败才算没发出（RT 一定没被消费，可以立刻重试）；
    读超时 / 连接被重置 / 5xx / 空响应 / 重定向，一律按**已发出**处理。
    """
    text = str(error or "").lower()
    if not text:
        return True                       # 认不出来 → 保守当已发出
    return not any(marker in text for marker in _PRESEND_MARKERS)


def replay_blocked(record: dict | None, digest: str, now: float,
                   ttl: int = UNCERTAIN_TTL_SECONDS) -> bool:
    """同 (账号, 当前 RT) 是否还在「结果未知」保护期内。纯函数，便于测试。"""
    if not record or not digest:
        return False
    if str(record.get("digest") or "") != str(digest):
        return False
    try:
        at = float(record.get("at"))
    except (TypeError, ValueError):
        return False
    if at <= 0:
        # 没有时间戳就是没有证据：宁可放行，也不靠来历不明的时间把账号冻住。
        return False
    return (float(now) - at) < ttl


# ---------------------------------------------------------------------------
# 未决记录（system_settings）
# ---------------------------------------------------------------------------

def _uncertain_key(uid: str) -> str:
    return UNCERTAIN_KEY_PREFIX + str(uid or "")


def read_uncertain(uid: str) -> dict:
    from admin.db import SessionLocal
    from admin.models import SystemSetting

    try:
        with SessionLocal() as probe:
            row = probe.get(SystemSetting, _uncertain_key(uid))
            if row is None or not row.value:
                return {}
            data = json.loads(row.value)
            return data if isinstance(data, dict) else {}
    except Exception:                                          # noqa: BLE001
        return {}


def write_uncertain(uid: str, digest: str, error: str) -> None:
    from admin.db import SessionLocal
    from admin.models import SystemSetting

    try:
        with SessionLocal() as probe:
            key = _uncertain_key(uid)
            row = probe.get(SystemSetting, key)
            payload = json.dumps(
                {"digest": digest, "at": time.time(),
                 "error": str(error or "")[:300]}, ensure_ascii=False)
            if row is None:
                probe.add(SystemSetting(key=key, value=payload))
            else:
                row.value = payload
            probe.commit()
    except Exception:                                          # noqa: BLE001
        _logger.debug("记录刷新未决失败 uid=%s", str(uid or "")[:8], exc_info=True)


def clear_uncertain(uid: str) -> None:
    from admin.db import SessionLocal
    from admin.models import SystemSetting

    try:
        with SessionLocal() as probe:
            row = probe.get(SystemSetting, _uncertain_key(uid))
            if row is not None and (row.value or "{}") != "{}":
                row.value = "{}"
                probe.commit()
    except Exception:                                          # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 轮换必落库（CAS）
# ---------------------------------------------------------------------------

def persist_rotated(uid: str, old_rt: str, new_json: str) -> bool:
    """把轮换后的凭证写回库：``uid`` 相同且库里仍是 ``old_rt`` 才写。

    返回是否真的写了。库里已被别的写者换成新 RT 时返回 False（采纳它的那份，
    绝不覆盖）——这正是 CAS 的意义：两个请求同时拿到 401 时，落败者不能把
    赢家刚换好的 refreshToken 盖回旧值。
    """
    if not uid or not old_rt or not new_json:
        return False
    from admin.db import SessionLocal
    from admin.models import Account

    for attempt in range(3):
        try:
            with SessionLocal() as db:
                rows = db.query(Account).filter(Account.uid == uid).all()
                targets = [row for row in rows
                           if _refresh_token_of(row.auth_json) == old_rt]
                if not targets:
                    return False
                for row in targets:
                    row.auth_json = new_json
                db.commit()
                return True
        except Exception:                                      # noqa: BLE001
            if attempt == 2:
                _logger.warning("轮换后凭证落库失败 uid=%s", str(uid or "")[:8],
                                exc_info=True)
                return False
            # SQLite 写锁是毫秒级的：撞一次就短重试，绝不能让新 RT 白丢。
            time.sleep(0.2 * (attempt + 1))
    return False


# ---------------------------------------------------------------------------
# 单飞 / 宽限表
# ---------------------------------------------------------------------------

class _Call:
    """一次在途刷新：``done`` 置位后 ``result`` 可读。"""

    __slots__ = ("done", "result")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result = None


class _Result:
    __slots__ = ("ok", "auth_json", "error")

    def __init__(self, ok: bool, auth_json: str = "", error: str = "") -> None:
        self.ok = ok
        self.auth_json = auth_json
        self.error = error


_STATE = threading.Lock()
_INFLIGHT: dict[str, _Call] = {}
_RENEWED: dict[str, tuple[float, str]] = {}


def reset_state() -> None:
    """清空内存态（测试用；生产不需要）。"""
    with _STATE:
        _INFLIGHT.clear()
        _RENEWED.clear()


def _sweep_renewed_locked() -> None:
    if len(_RENEWED) <= _RENEWED_MAX:
        return
    cutoff = time.monotonic() - 2 * REFRESH_GRACE_SECONDS
    for key, (at, _json) in list(_RENEWED.items()):
        if at < cutoff:
            _RENEWED.pop(key, None)


def _state_key(uid: str, rt: str) -> str:
    """单飞/宽限的键：账号 + **当前 refresh token**。

    RT 进键是为了把「持有旧快照的调用方」与「已换新的调用方」区分开。
    """
    return f"{uid}\n{rt}"


class _Guard:
    """挂在 ``CredentialManager.refresh_guard`` 上的守卫。"""

    # ---- 与 converter 的契约 ------------------------------------------
    def before(self, manager, session: dict, auth: dict) -> dict | None:
        """返回可复用的凭证 dict（不必打上游），或 None（本线程负责发请求）。"""
        if getattr(manager, "path", None) is not None:
            return None                                   # 文件模式自己原子写回
        uid = str((session.get("account") or {}).get("uid") or "").strip()
        rt = str(auth.get("refreshToken") or "").strip()
        if not uid or not rt:
            return None
        digest = _rt_digest(rt)
        if replay_blocked(read_uncertain(uid), digest, time.time()):
            raise RefreshBlocked(
                "上一次刷新已发出但结果未知（超时/响应丢失），本轮不重放同一枚 "
                "refreshToken；等它自然恢复或人工重登")
        key = _state_key(uid, rt)
        with _STATE:
            cached = _RENEWED.get(key)
            call = _INFLIGHT.get(key)
            leader = call is None
            if leader:
                call = _Call()
                _INFLIGHT[key] = call
        if cached and time.monotonic() - cached[0] < REFRESH_GRACE_SECONDS:
            if leader:
                with _STATE:
                    _INFLIGHT.pop(key, None)
                call.result = _Result(ok=True, auth_json=cached[1])
                call.done.set()
            manager._cr_ctx = (uid, rt, key, call, False)
            return json.loads(cached[1])
        if not leader:
            call.done.wait(REFRESH_WAIT_SECONDS)
            res = call.result
            if res is None:
                raise RefreshBlocked("等待同账号在途刷新超时")
            if res.ok:
                manager._cr_ctx = (uid, rt, key, call, False)
                return json.loads(res.auth_json)
            raise RuntimeError(res.error or "同账号在途刷新失败")
        manager._cr_ctx = (uid, rt, key, call, True)
        return None

    def after_success(self, manager, session: dict) -> None:
        ctx = getattr(manager, "_cr_ctx", None)
        manager._cr_ctx = None
        if not ctx:
            return
        uid, _rt, key, call, _leader = ctx
        auth_json = json.dumps(session, ensure_ascii=False)
        with _STATE:
            _INFLIGHT.pop(key, None)
            if _refresh_token_of(auth_json) != _rt:
                # 只有真的换了一枚 RT 才进宽限表：没轮换（上游少回字段）时
                # 结果可复用性等于零，缓存反而会让后续刷新拿不到新 accessToken。
                _RENEWED[key] = (time.monotonic(), auth_json)
                _sweep_renewed_locked()
        call.result = _Result(ok=True, auth_json=auth_json)
        call.done.set()
        clear_uncertain(uid)
        persist_rotated(uid, _rt, auth_json)

    def after_failure(self, manager, session: dict, error: Exception) -> None:
        ctx = getattr(manager, "_cr_ctx", None)
        manager._cr_ctx = None
        if not ctx:
            return
        uid, rt, key, call, _leader = ctx
        text = str(error or "")
        with _STATE:
            _INFLIGHT.pop(key, None)
        call.result = _Result(ok=False, error=text)
        call.done.set()
        from admin.upstream_errors import refresh_dead_kind

        if refresh_dead_kind(text) in TERMINAL_KINDS:
            clear_uncertain(uid)                      # RT 已确定不能用，不必再挡
        elif sent_before_failure(text):
            write_uncertain(uid, _rt_digest(rt), text)


GUARD = _Guard()


def install() -> None:
    """把守卫挂到 ``CredentialManager`` 上；重复调用无副作用。"""
    from converter import CredentialManager

    CredentialManager.refresh_guard = GUARD
