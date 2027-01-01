"""凭证刷新保护：轮换必落库（CAS）/ 同 RT 单飞与宽限 / 未决防重放。

背景：`CredentialManager._refresh()` 在 DB 模式下只更新内存，落库靠调用方回写。
任何中途抛异常的路径都会把上游轮换出来的新 refreshToken 扔掉，库里留着已被消费
的旧 RT，下一次刷新撞 `invalid_grant: refresh token revoked` —— 账号从此恒 401。
这里锁住守卫的四条行为：
  * 刷新成功 → 不靠调用方，守卫自己 CAS 落库；
  * 库里已被别的写者换新 → 绝不覆盖；
  * 请求已发出但结果未知 → 记未决，24h 内不重放同一枚 RT；
  * 连接都没建立的失败、应用层明确拒绝 → 不记未决。
"""

import json
import threading
import unittest
from unittest.mock import patch

from admin import backend  # noqa: F401  导入即挂上刷新守卫
from admin import credential_refresh as cr
from admin import db as database
from admin.db import Base, init_db
from admin.models import Account
from admin.upstream_errors import refresh_dead_kind
from converter import CredentialManager


def _auth_json(rt="rt-1", at="at-1", uid="u1"):
    return json.dumps({
        "account": {"uid": uid, "nickname": uid},
        "auth": {"accessToken": at, "refreshToken": rt,
                 "expiresAt": 4102444800000},
    }, ensure_ascii=False)


def _rotated(rt="rt-2", at="at-2"):
    return {"accessToken": at, "refreshToken": rt, "expiresAt": 4102444800000}


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _Client:
    """替身 httpx.Client：记录每次刷新用的 RT，结果由 behaviour 决定。"""

    calls = []
    behaviour = None
    lock = threading.Lock()

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, headers=None, json=None):
        with _Client.lock:
            _Client.calls.append((headers or {}).get("X-Refresh-Token"))
        return _Client.behaviour(headers or {})


class CredentialRefreshTest(unittest.TestCase):
    def setUp(self):
        self.engine = database.engine
        Base.metadata.drop_all(self.engine)
        Base.metadata.create_all(self.engine)
        init_db()
        cr.reset_state()
        _Client.calls = []
        _Client.behaviour = lambda headers: _Resp({"code": 0, "data": _rotated()})
        with database.SessionLocal() as db:
            db.add(Account(name="u1", uid="u1", auth_json=_auth_json(),
                           balance_remain=100))
            db.commit()

    def _row_auth(self):
        with database.SessionLocal() as db:
            return json.loads(db.query(Account).filter(Account.uid == "u1").one().auth_json)

    def _refresh(self):
        with patch("converter.httpx.Client", _Client):
            manager = CredentialManager.from_json(_auth_json())
            manager.force_refresh()
        return manager

    def test_rotated_credential_is_persisted_without_caller_writeback(self):
        self._refresh()
        self.assertEqual(self._row_auth()["auth"]["refreshToken"], "rt-2")
        self.assertEqual(self._row_auth()["auth"]["accessToken"], "at-2")

    def test_gateway_session_safe_does_not_cool_blocked_refresh(self):
        from admin.db import SessionLocal
        from admin.routers import proxy

        class _BlockedSession:
            def __init__(self, auth_json):
                self._json = auth_json

            def get_headers(self, *args, **kwargs):
                raise cr.RefreshBlocked("blocked for test")

            def updated_json(self):
                return self._json

            def close(self):
                pass

        with SessionLocal() as db:
            acc = db.query(Account).filter(Account.uid == "u1").one()
            with patch.object(backend, "AccountSession", _BlockedSession):
                sess = proxy._account_session_safe(db, acc)
            self.assertIsNone(sess)
            db.expire_all()
            row = db.query(Account).filter(Account.uid == "u1").one()
            self.assertIsNone(row.cool_until)
            self.assertIsNone(row.last_err_at)

    def test_cas_does_not_overwrite_newer_writer(self):
        def behaviour(headers):
            # 另一个写者在刷新往返期间已经把库里的 RT 换成 rt-9
            with database.SessionLocal() as db:
                row = db.query(Account).filter(Account.uid == "u1").one()
                row.auth_json = _auth_json(rt="rt-9", at="at-9")
                db.commit()
            return _Resp({"code": 0, "data": _rotated()})

        _Client.behaviour = behaviour
        self._refresh()
        self.assertEqual(self._row_auth()["auth"]["refreshToken"], "rt-9")

    def test_unknown_result_blocks_replay_of_same_rt(self):
        def behaviour(headers):
            raise TimeoutError("read timed out")

        _Client.behaviour = behaviour
        with patch("converter.httpx.Client", _Client):
            manager = CredentialManager.from_json(_auth_json())
            with self.assertRaises(RuntimeError):
                manager.force_refresh()
            with self.assertRaises(cr.RefreshBlocked):
                manager.force_refresh()
        self.assertEqual(len(_Client.calls), 1)          # 第二次没打上游
        record = cr.read_uncertain("u1")
        self.assertEqual(record["digest"], cr._rt_digest("rt-1"))

    def test_presend_failure_does_not_block_retry(self):
        def behaviour(headers):
            raise ConnectionRefusedError("Connection refused")

        _Client.behaviour = behaviour
        with patch("converter.httpx.Client", _Client):
            manager = CredentialManager.from_json(_auth_json())
            with self.assertRaises(RuntimeError):
                manager.force_refresh()
            self.assertEqual(cr.read_uncertain("u1"), {})
            _Client.behaviour = lambda headers: _Resp({"code": 0, "data": _rotated()})
            manager.force_refresh()
        self.assertEqual(len(_Client.calls), 2)
        self.assertEqual(self._row_auth()["auth"]["refreshToken"], "rt-2")

    def test_terminal_rejection_does_not_record_uncertain(self):
        def behaviour(headers):
            return _Resp({"code": 12153,
                          "msg": "invalid_grant: refresh token revoked"})

        _Client.behaviour = behaviour
        with patch("converter.httpx.Client", _Client):
            manager = CredentialManager.from_json(_auth_json())
            with self.assertRaises(RuntimeError):
                manager.force_refresh()
        self.assertEqual(cr.read_uncertain("u1"), {})
        self.assertEqual(self._row_auth()["auth"]["refreshToken"], "rt-1")

    def test_grace_reuses_result_for_second_manager(self):
        first = self._refresh()
        with patch("converter.httpx.Client", _Client):
            second = CredentialManager.from_json(_auth_json())
            second.force_refresh()
        self.assertEqual(len(_Client.calls), 1)
        self.assertEqual(json.loads(first.export_json())["auth"]["refreshToken"], "rt-2")
        self.assertEqual(json.loads(second.export_json())["auth"]["refreshToken"], "rt-2")

    def test_concurrent_refreshes_share_one_upstream_call(self):
        def behaviour(headers):
            threading.Event().wait(0.2)
            return _Resp({"code": 0, "data": _rotated()})

        _Client.behaviour = behaviour
        managers = [CredentialManager.from_json(_auth_json()) for _ in range(3)]
        errors = []

        def run(manager):
            try:
                manager.force_refresh()
            except Exception as exc:  # pragma: no cover - 失败时给出原因
                errors.append(exc)

        with patch("converter.httpx.Client", _Client):
            threads = [threading.Thread(target=run, args=(m,)) for m in managers]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(_Client.calls), 1)
        for manager in managers:
            self.assertEqual(
                json.loads(manager.export_json())["auth"]["refreshToken"], "rt-2")

    def test_replay_blocked_expires_after_ttl(self):
        record = {"digest": "abc", "at": 1000.0}
        self.assertTrue(cr.replay_blocked(record, "abc", 1000.0 + 10))
        self.assertFalse(cr.replay_blocked(
            record, "abc", 1000.0 + cr.UNCERTAIN_TTL_SECONDS + 1))
        self.assertFalse(cr.replay_blocked(record, "other", 1000.0 + 10))

    def test_dead_kind_classification(self):
        self.assertEqual(refresh_dead_kind("invalid_grant: refresh token revoked"), "revoked")
        self.assertEqual(refresh_dead_kind(
            "401 Authorization Required openresty"), "gateway401")
        self.assertEqual(refresh_dead_kind("code 12153 请重新登录"), "12153")
        self.assertEqual(refresh_dead_kind("刷新 token 网络失败：timed out"), "unknown")


if __name__ == "__main__":
    unittest.main()
