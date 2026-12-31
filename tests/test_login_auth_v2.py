"""新版 WorkBuddy 登录页（auth-v2 signin）短信链路：2026-12 上游改版回归。

背景：旧 Keycloak 登录页 302 → /login/（SPA），HTML 里不再有 `data-idp="oneid"`
入口，旧 `start_login()` 直接报「登录页未提供 OneID 入口」。新版链路口径：
`/auth-v2/realms/copilot/signin` 的 phone/login → phone/sms → phone/verify →
finalize(response_type=token) → 凭证；旧链保留为回退。
"""

import json
import types
import unittest

from admin import wb_login


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="", headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeCookies:
    def __init__(self, names=()):
        self.jar = [types.SimpleNamespace(name=n, value="v", domain=".workbuddy.cn") for n in names]


class FakeClient:
    """按 URL 子串路由的假 client；记录每次调用便于断言。"""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.cookies = FakeCookies()

    def _dispatch(self, method, url, params=None, json_body=None, headers=None):
        self.calls.append({"method": method, "url": url, "params": params or {},
                           "json": json_body or {}, "headers": headers or {}})
        for key, resp in self.routes:
            if key in url:
                if callable(resp):
                    return resp(params or {}, json_body or {})
                return resp
        raise AssertionError(f"未配置的 URL: {method} {url}")

    def get(self, url, params=None, headers=None, **kw):
        return self._dispatch("GET", url, params=params, headers=headers)

    def post(self, url, json=None, headers=None, **kw):
        return self._dispatch("POST", url, json_body=json, headers=headers)

    def close(self):
        pass


def _session(routes, **kw):
    sess = wb_login.PhoneLoginSession(sid="sid-1", client=FakeClient(routes))
    for k, v in kw.items():
        setattr(sess, k, v)
    return sess


OK_CHECK = types.SimpleNamespace(ok=True, meta={"uid": "u-1"}, reason="")


class AuthV2LoginTests(unittest.TestCase):
    def setUp(self):
        self._orig_fetch = wb_login._fetch_account_by_token
        self._orig_check = wb_login.validate_credential
        wb_login._fetch_account_by_token = lambda token: {"uid": "u-1", "nickname": "t"}
        wb_login.validate_credential = lambda cred: OK_CHECK

    def tearDown(self):
        wb_login._fetch_account_by_token = self._orig_fetch
        wb_login.validate_credential = self._orig_check

    # -- 第 1 步：建会话 ---------------------------------------------------
    def test_start_login_prefers_v2_and_skips_keycloak(self):
        routes = [
            ("/v2/plugin/auth/state", FakeResponse(payload={
                "code": 0, "data": {"state": "st-1", "authUrl": "https://x/login"}})),
            ("/auth-v2/realms/copilot/signin/phone/login", FakeResponse(payload={
                "session_state": "ss-1", "request_id": "r-1"})),
        ]
        orig = wb_login._new_session
        wb_login._new_session = lambda: _session(routes)
        try:
            sess = wb_login.start_login()
        finally:
            wb_login._new_session = orig
        try:
            self.assertEqual(sess.signin_state, "ss-1")
            self.assertEqual(sess.plugin_state, "st-1")
            urls = [c["url"] for c in sess.client.calls]
            self.assertTrue(any("/signin/phone/login" in u for u in urls))
            self.assertFalse(any("/console/auth/login" in u for u in urls))
            self.assertIn(sess.sid, wb_login._sessions)
        finally:
            wb_login._sessions.pop(sess.sid, None)

    def test_start_login_prefer_v2_false_skips_signin_v2(self):
        routes = [
            ("/v2/plugin/auth/state", FakeResponse(payload={
                "code": 0, "data": {"state": "st-1", "authUrl": "https://x/login"}})),
            ("/console/auth/login", FakeResponse(status_code=302, headers={"location": "/auth/realms/copilot/auth"})),
            ("/auth/realms/copilot/auth", FakeResponse(
                text='<a data-idp="oneid" href="/auth/realms/copilot/broker/oneid/login?x=1">OneID</a>')),
            ("/broker/oneid/login", FakeResponse(status_code=302,
                                                headers={"location": "https://oauth2.account.tencent.com/v1/authorize?state=os-1"})),
            ("oauth2.account.tencent.com/v1/authorize", FakeResponse(status_code=200, text="ok")),
        ]
        orig = wb_login._new_session
        wb_login._new_session = lambda: _session(routes)
        try:
            sess = wb_login.start_login(prefer_v2=False)
        finally:
            wb_login._new_session = orig
        try:
            self.assertEqual(sess.signin_state, "")
            self.assertEqual(sess.oneid_state, "os-1")
            urls = [c["url"] for c in sess.client.calls]
            self.assertFalse(any("/auth-v2/" in u for u in urls))
        finally:
            wb_login._sessions.pop(sess.sid, None)

    # -- 发码 -------------------------------------------------------------
    def test_send_sms_v2(self):
        routes = [("/signin/phone/sms", FakeResponse(payload={"status": "ok", "retry_after": 60}))]
        sess = _session(routes, signin_state="ss-1", plugin_state="st-1")
        out = wb_login._send_sms_locked(sess, "13800000000", "86")
        self.assertEqual(out["expires_in"], 60)
        call = sess.client.calls[0]
        self.assertTrue(call["url"].endswith("/auth-v2/realms/copilot/signin/phone/sms"))
        self.assertEqual(call["json"], {"session_state": "ss-1", "phone": "+8613800000000"})
        self.assertEqual(sess.mobile, "13800000000")

    def test_send_sms_v2_captcha_required(self):
        routes = [("/signin/phone/sms", FakeResponse(
            payload={"status": "captcha_required", "captchaAppId": "x"}))]
        sess = _session(routes, signin_state="ss-1")
        with self.assertRaises(wb_login.WbLoginError) as ctx:
            wb_login._send_sms_locked(sess, "13800000000", "86")
        self.assertEqual(ctx.exception.reason, "need_captcha")
        self.assertEqual(ctx.exception.step, "sms_send")

    def test_send_sms_v2_rejects_switching_mobile(self):
        routes = [("/signin/phone/sms", FakeResponse(payload={"status": "ok"}))]
        sess = _session(routes, signin_state="ss-1", mobile="13800000000", country_code="86")
        with self.assertRaises(wb_login.WbLoginError):
            wb_login._send_sms_locked(sess, "13900000000", "86")
        self.assertEqual(sess.client.calls, [])

    # -- 验码 -------------------------------------------------------------
    def _finalize_route(self):
        return ("/signin/finalize", FakeResponse(payload={
            "access_token": "at-1", "refresh_token": "rt-1",
            "expires_in": 3600, "refresh_expires_in": 86400,
            "token_type": "Bearer", "enterprise_id": ""}))

    def test_verify_ready_to_login_finalizes(self):
        routes = [
            ("/signin/phone/verify", FakeResponse(payload={"status": "ready_to_login", "ticket": "tk-1"})),
            self._finalize_route(),
        ]
        sess = _session(routes, signin_state="ss-1", mobile="13800000000")
        out = wb_login.verify_sms(sess, "123456")
        self.assertEqual(out["meta"]["uid"], "u-1")
        cred = json.loads(out["credential"])
        self.assertEqual(cred["auth"]["accessToken"], "at-1")
        self.assertEqual(cred["auth"]["refreshToken"], "rt-1")
        finalize = [c for c in sess.client.calls if c["url"].endswith("/signin/finalize")][0]
        self.assertEqual(finalize["params"]["ticket"], "tk-1")
        self.assertEqual(finalize["params"]["response_type"], "token")
        self.assertEqual(finalize["params"]["session_state"], "ss-1")
        verify = sess.client.calls[0]
        self.assertEqual(verify["json"]["phone"], "+8613800000000")
        self.assertEqual(verify["json"]["sms_code"], "123456")

    def test_verify_bad_code_is_friendly(self):
        routes = [("/signin/phone/verify", FakeResponse(
            status_code=400, payload={"errno": "invalid_sms_code", "error": "bad"}))]
        sess = _session(routes, signin_state="ss-1", mobile="13800000000")
        with self.assertRaises(wb_login.WbLoginError) as ctx:
            wb_login.verify_sms(sess, "000000")
        self.assertIn("验证码错误", ctx.exception.message)

    def test_verify_confirm_bind_then_finalize(self):
        routes = [
            ("/signin/phone/verify", FakeResponse(payload={
                "status": "confirm_bind", "confirm_token": "ct-1"})),
            ("/signin/phone/confirm", FakeResponse(payload={
                "status": "ready_to_login", "ticket": "tk-2"})),
            self._finalize_route(),
        ]
        sess = _session(routes, signin_state="ss-1", mobile="13800000000")
        wb_login.verify_sms(sess, "123456")
        confirm = [c for c in sess.client.calls if c["url"].endswith("/signin/phone/confirm")][0]
        self.assertEqual(confirm["json"], {"session_state": "ss-1", "confirm_token": "ct-1"})

    def test_verify_account_select_picks_first(self):
        routes = [
            ("/signin/phone/verify", FakeResponse(payload={
                "status": "account_select_required", "ticket": "tk-3",
                "accounts": [
                    {"user_id": "u-1", "enterprise_id": "ent-1", "nickname": "t"},
                    {"user_id": "u-2", "enterprise_id": "ent-2", "nickname": "t2"},
                ]})),
            ("/signin/account/select", FakeResponse(payload={"ticket": "tk-4"})),
            self._finalize_route(),
        ]
        sess = _session(routes, signin_state="ss-1", mobile="13800000000")
        wb_login.verify_sms(sess, "123456")
        select = [c for c in sess.client.calls if "/signin/account/select" in c["url"]][0]
        self.assertEqual(select["params"], {"ticket": "tk-3", "enterprise_id": "ent-1", "user_id": "u-1"})

    def test_verify_oneid_required_exchanges_code(self):
        routes = [
            ("/signin/phone/verify", FakeResponse(payload={
                "status": "oneid_required", "state_token": "st-9"})),
            ("/signin/oneid/exchange", FakeResponse(payload={"ticket": "tk-5"})),
            self._finalize_route(),
        ]
        sess = _session(routes, signin_state="ss-1", mobile="13800000000")
        orig = wb_login._fetch_login_accounts
        wb_login._fetch_login_accounts = lambda s: ([], "code-1")
        try:
            wb_login.verify_sms(sess, "123456")
        finally:
            wb_login._fetch_login_accounts = orig
        self.assertEqual(sess.sms_state_token, "st-9")
        ex = [c for c in sess.client.calls if c["url"].endswith("/signin/oneid/exchange")][0]
        self.assertEqual(ex["params"], {"session_state": "ss-1", "code": "code-1"})

    def test_verify_without_code_sent_raises(self):
        sess = _session([])
        with self.assertRaises(wb_login.WbLoginError):
            wb_login.verify_sms(sess, "123456")


if __name__ == "__main__":
    unittest.main()
