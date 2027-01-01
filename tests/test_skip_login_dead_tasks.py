"""定时任务跳过「登录态已失效」账号：签到 / 成长计划巡检 / 成长任务都不再发上游请求。

背景：账号被上游吊销后 `_looks_login_dead` 已能让选号避开它，但签到、成长计划、
成长任务仍每小时拿死凭据打上游，白白换一个 401（还污染风控观测）。这里锁住：
  - `maintenance.login_required` 是唯一口径；
  - 三个定时入口在调用上游前就跳过，且跳过原因写成 skipped='login_required'
    （巡检仍落一条 ok=0 记录，让「巡检连败告警」照旧触发）。
"""

import datetime
import importlib
import unittest
from unittest.mock import patch

from admin import backend, maintenance
from admin import db as database
from admin.db import Base, init_db
from admin.models import Account, GrowthPlanRecord

scheduler = importlib.import_module("admin.scheduler")
growth_plan = importlib.import_module("admin.growth_plan")


def _dead(name="dead"):
    return Account(
        name=name, uid=name, auth_json='{"test": 1}', balance_remain=100,
        last_err_at=datetime.datetime.utcnow(),
        last_err_msg="登录态被上游拒绝，需重新登录",
    )


def _healthy(name="ok"):
    return Account(name=name, uid=name, auth_json='{"test": 1}', balance_remain=100)


class _FakeCheckinSession:
    """替身 AccountSession：只回答签到接口。"""

    calls = []

    def __init__(self, auth_json):
        type(self).calls.append(auth_json)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_checkin_status(self):
        return {"today_checked_in": True}

    def updated_json(self):
        return '{"test": 1}'


class _BoomSession:
    """不该被构造：构造即失败，证明跳过了上游调用。"""

    def __init__(self, auth_json):
        raise AssertionError("登录态失效的账号不应再创建上游会话")


class _Lease:
    def renew(self):
        return True

    def release(self):
        return None


class SkipLoginDeadTasksTest(unittest.TestCase):
    def setUp(self):
        self.engine = database.engine
        self.factory = database.SessionLocal
        Base.metadata.drop_all(self.engine)
        Base.metadata.create_all(self.engine)
        init_db()
        self.db = self.factory()
        self.dead = _dead()
        self.ok = _healthy()
        self.db.add_all([self.dead, self.ok])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_helper_matches_evidence(self):
        self.assertTrue(maintenance.login_required(self.dead))
        self.assertFalse(maintenance.login_required(self.ok))

    def test_daily_checkin_skips_dead_account(self):
        _FakeCheckinSession.calls = []
        with patch.object(backend, "AccountSession", _FakeCheckinSession):
            res = scheduler.run_daily_checkin(self.db)
        # 只有健康号走过上游；死号既不计失败也不计已领
        self.assertEqual(res["skipped_login"], 1)
        self.assertEqual(res["failed"], 0)
        self.assertEqual(res["skipped_already"], 1)
        self.assertEqual(len(_FakeCheckinSession.calls), 1)
        dead_rows = [d for d in res["detail"] if d["status"] == "skipped_login"]
        self.assertEqual([d["account_id"] for d in dead_rows], [self.dead.id])
        self.assertIn("登录态失效已跳过", res["summary"])

    def test_growth_plan_skips_dead_account_without_upstream_call(self):
        # 只留死号（健康号停用），保证任何一次上游会话构造都会让测试失败
        self.ok.status = "disabled"
        self.db.commit()
        with patch.object(growth_plan, "AccountSession", _BoomSession):
            res = growth_plan.run_growth_plan(self.db, lease=_Lease())
        self.assertEqual(res["processed"], 1)
        dead_detail = res["detail"][0]
        self.assertEqual(dead_detail["account_id"], self.dead.id)
        self.assertEqual(dead_detail.get("skipped"), "login_required")
        self.assertFalse(dead_detail["ok"])
        # 仍落一条巡检记录：告警脚本靠它发现「登录态失效（已停止请求）」
        rows = (self.db.query(GrowthPlanRecord)
                .filter(GrowthPlanRecord.account_id == self.dead.id,
                        GrowthPlanRecord.action == "巡检").all())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].ok, 0)
        self.assertIn("login_required", rows[0].result_json)

    def test_growth_tasks_returns_early_when_all_accounts_dead(self):
        self.ok.status = "disabled"
        self.db.commit()
        growth_router = importlib.import_module("admin.routers.growth")
        with patch.object(growth_router, "growth_tasks", side_effect=RuntimeError("no net")):
            res = scheduler.run_growth_tasks()
        self.assertEqual(res["accounts"], 0)
        self.assertEqual(res["skipped_login"], [self.dead.id])
        self.assertIn("登录态失效已跳过", res["msg"])


if __name__ == "__main__":
    unittest.main()
