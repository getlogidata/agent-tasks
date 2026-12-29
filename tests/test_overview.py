"""Test hành vi cho tab Tổng quan: việc cần làm hôm nay (theo trạng thái hiện tại) và khoảng thời gian xem.

Chạy: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="agent_tasks_test_")
os.environ["AGENT_TASKS_CONFIG"] = str(Path(_TMP) / "no-config.json")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_tasks import core  # noqa: E402

DAY = 86400


class Base(unittest.TestCase):
    def setUp(self):
        self.con = core.connect(str(Path(_TMP) / f"{self.id()}.db"))

    def tearDown(self):
        self.con.close()

    def plan(self, tasks, repo="r"):
        r = core.create_plan(self.con, "P", repo=repo, tasks=tasks)
        return r["plan_id"], r["tasks"]

    def today(self, **kw):
        return {i["task"]: i["reasons"] for i in core.overview(self.con, **kw)["today"]}


class Today(Base):
    def test_reasons_and_order(self):
        eod = datetime.now(core.TZ).strftime("%Y-%m-%d")
        _, t = self.plan([
            {"key": "human", "title": "duyệt", "assignee": "human"},
            {"key": "due", "title": "hạn hôm nay", "due": eod},
            {"key": "late", "title": "quá hạn", "due": "2020-01-01"},
            {"key": "wait", "title": "chưa tới lượt", "assignee": "human", "depends_on": ["due"]},
        ])
        items = core.overview(self.con)["today"]
        self.assertEqual([i["task"] for i in items], [t["late"], t["due"], t["human"]])
        self.assertEqual(items[1]["unlocks"], 1)

    def test_leaves_list_as_soon_as_state_changes(self):
        _, t = self.plan([{"key": "a", "title": "a"}])
        core.start_task(self.con, t["a"], "main")
        core.finish_task(self.con, t["a"], "blocked", "chờ khách", actor="main")
        self.assertEqual(self.today(), {t["a"]: ["blocked"]})
        core.update_task(self.con, t["a"], follow_up="+3d")  # hẹn nhắc lại sau: hôm nay không cần làm
        self.assertEqual(self.today(), {})
        core.set_status(self.con, t["a"], "done")
        self.assertEqual(self.today(), {})

    def test_project_filter(self):
        _, a = self.plan([{"key": "a", "title": "a", "assignee": "human"}], repo="x")
        self.plan([{"key": "b", "title": "b", "assignee": "human"}], repo="y")
        self.assertEqual(list(self.today(project="x")), [a["a"]])

    def test_suggestions_are_capped_and_keep_the_most_blocking(self):
        _, t = self.plan([{"key": f"h{i}", "title": str(i), "assignee": "human"} for i in range(8)]
                         + [{"key": f"k{i}", "title": str(i)} for i in range(8)]
                         + [{"key": "after", "title": "sau h7", "depends_on": ["h7"]}])
        got = self.today()
        self.assertEqual(list(got.values()), [["human"]] * 5 + [["next"]] * 3)
        self.assertEqual(next(iter(got)), t["h7"])


class TodayBrief(Base):
    def test_same_items_as_dashboard_each_task_once(self):
        _, t = self.plan([{"key": "late", "title": "trễ", "due": "2020-01-01"},
                          {"key": "stuck", "title": "vừa trễ vừa kẹt", "due": "2020-01-01"},
                          {"key": "me", "title": "duyệt", "assignee": "human"}], repo="x")
        self.plan([{"key": "o", "title": "project khác"}], repo="y")
        core.set_status(self.con, t["stuck"], "blocked", "chờ khách")
        b = core.today_brief(self.con, "x")
        self.assertEqual([[i["task"] for i in b[k]] for k in ("urgent", "decisions", "suggested")],
                         [[t["late"]], [t["stuck"]], [t["me"]]])
        self.assertGreater(b["decisions"][0]["days_late"], 0)
        shown = {i["task"] for i in core.overview(self.con, project="x")["today"]}
        self.assertEqual(shown, set(t.values()))
        with self.assertRaises(core.TaskError):  # gõ sai tên: báo lỗi, không trả danh sách rỗng như "không có việc"
            core.today_brief(self.con, "khong-co")


class PriorityPlans(Base):
    def test_order_and_reasons(self):
        many = [{"key": f"n{i}", "title": str(i), "depends_on": ["q"]} for i in range(3)]
        self.plan([{"key": "a", "title": "agent tự làm được, không có gì gấp"}])
        human, _ = self.plan([{"key": "q", "title": "chốt", "assignee": "human"}] + many)
        stuck, s = self.plan([{"key": "q", "title": "chờ khách"}] + many[:2])
        self.plan([{"key": "q", "title": "chỉ giữ 1 việc", "assignee": "human"}] + many[:1])
        late, _ = self.plan([{"key": "l", "title": "trễ", "due": "2020-01-01"}])
        core.set_status(self.con, s["q"], "blocked", "chờ khách")
        o = core.overview(self.con)
        self.assertEqual([(p["plan"], p["reasons"], p["held"]) for p in o["priority_plans"]],
                         [(late, ["overdue"], 0), (human, ["human"], 3), (stuck, ["stuck"], 2)])
        core.update_task(self.con, s["q"], follow_up="+3d")  # đã hẹn nhắc lại: chưa cần xử lý
        self.assertNotIn(stuck, [p["plan"] for p in core.overview(self.con)["priority_plans"]])


class Range(Base):
    def test_range_limits_stats_but_not_current_state(self):
        _, t = self.plan([{"key": "old", "title": "old"}, {"key": "new", "title": "new"},
                          {"key": "stuck", "title": "stuck"}])
        for k in ("old", "new"):
            core.start_task(self.con, t[k], "main")
            core.finish_task(self.con, t[k], "done", "đã xong", actor="main")
        core.set_status(self.con, t["stuck"], "blocked", "chờ")
        ts = time.time() - 20 * DAY
        for k in ("old", "stuck"):
            self.con.execute("UPDATE tasks SET created_at=?, started_at=?, finished_at=?, last_event_at=?, updated_at=?"
                             " WHERE id=?", (ts, ts, ts if k == "old" else None, ts, ts, core.tid(t[k])))
        self.con.execute("UPDATE events SET ts=? WHERE task_id=?", (ts, core.tid(t["old"])))
        for days, done, bars in ((3, 1, 3), (7, 1, 7), (30, 2, 30), (0, 2, 21)):
            o = core.overview(self.con, days=days)
            self.assertEqual((o["period"]["done"], len(o["throughput"]), sum(x["done"] for x in o["throughput"])),
                             (done, bars, done), days)
            self.assertEqual(o["burnup"][-1]["done"], 2)
            self.assertEqual(o["kpi"]["blocked_failed"], 1)
            self.assertEqual([i["task"] for i in o["today"]], [t["stuck"]])


if __name__ == "__main__":
    unittest.main()
