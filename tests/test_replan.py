"""Test hành vi cho replan: hẹn giờ (wake / follow_up), thao tác cấu trúc (split / merge / supersede),
lịch sử replan, chẩn đoán plan_review / review_hint, nâng cấp DB cũ. Thư viện chuẩn, DB SQLite tạm.

Chạy: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="agent_tasks_test_")
os.environ["AGENT_TASKS_CONFIG"] = str(Path(_TMP) / "no-config.json")  # cấu hình mặc định, không đọc config máy
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_tasks import core  # noqa: E402

DAY = 86400


class Base(unittest.TestCase):
    def setUp(self):
        self.path = Path(_TMP) / f"{self.id()}.db"
        self.path.unlink(missing_ok=True)
        self.con = core.connect(str(self.path))

    def tearDown(self):
        self.con.close()

    def plan(self, title, tasks, repo="r"):
        r = core.create_plan(self.con, title, repo=repo, tasks=tasks)
        return r["plan_id"], r["tasks"]

    def age(self, task_or_plan, days):
        """Đẩy mốc thời gian của task/plan về quá khứ (giả lập việc nằm im N ngày)."""
        ts = time.time() - days * DAY
        if task_or_plan.startswith("T"):
            self.con.execute("UPDATE tasks SET last_event_at=?, updated_at=?, created_at=? WHERE id=?",
                             (ts, ts, ts, core.tid(task_or_plan)))
        else:
            p = core.pid(task_or_plan)
            self.con.execute("UPDATE plans SET created_at=?, updated_at=? WHERE id=?", (ts, ts, p))
            self.con.execute("UPDATE events SET ts=? WHERE plan_id=?", (ts, p))

    def ready(self):
        return [t["id"] for t in core.ready_tasks(self.con)["parallel_batch"]]

    def attention(self):
        return {(a["kind"], a["task"]) for a in core.attention_items(self.con)}

    def finish(self, t, status, summary="kết thúc lượt", **kw):
        core.start_task(self.con, t, "m")
        return core.finish_task(self.con, t, status, summary, **kw)


class Schedule(Base):
    def test_wake_keeps_task_out_of_queue_until_due_then_returns_it(self):
        _, T = self.plan("p", [{"key": "watch", "title": "theo dõi DAG 2 ngày"}])
        self.finish(T["watch"], "paused", wake="+1d")
        self.assertNotIn(T["watch"], self.ready())
        self.assertFalse(self.attention(), "task đã hẹn giờ không được nhắc ở Cần chú ý")
        self.con.execute("UPDATE tasks SET wake_at=? WHERE id=?", (time.time() - 1, core.tid(T["watch"])))
        self.assertIn(T["watch"], self.ready())
        t = core.get_task(self.con, T["watch"])
        self.assertEqual((t["status"], t["wake"]), ("todo", None))

    def test_follow_up_silent_before_date_then_raises_follow_up_item(self):
        _, T = self.plan("p", [{"key": "ask", "title": "chờ khách chọn hướng"}])
        self.finish(T["ask"], "blocked", "chờ khách trả lời", blocked_on="khách", follow_up="+3d")
        self.assertEqual(core.get_task(self.con, T["ask"])["blocked_on"], "external")
        self.assertFalse(self.attention())
        self.con.execute("UPDATE tasks SET follow_up_at=? WHERE id=?", (time.time() - 1, core.tid(T["ask"])))
        self.assertEqual(self.attention(), {("follow_up", T["ask"])})
        core.start_task(self.con, T["ask"], "m", force=True)  # nhận lại → hẹn bị xoá
        self.assertIsNone(core.get_task(self.con, T["ask"])["follow_up"])


class Structure(Base):
    def test_split_moves_downstream_to_chosen_part_and_unblocks_it(self):
        _, T = self.plan("p", [{"key": "big", "title": "big"}, {"key": "after", "title": "after", "depends_on": ["big"]}])
        self.finish(T["big"], "blocked", "chờ khách")
        res = core.batch_tasks(self.con, [{"op": "split", "task_id": T["big"], "downstream_to": "now", "parts": [
            {"key": "now", "title": "phần làm ngay"},
            {"key": "wait", "title": "phần chờ", "blocked_reason": "chờ khách", "blocked_on": "external"}]}],
            atomic=True)
        P = res["results"][0]["parts"]
        self.assertEqual(core.get_task(self.con, T["after"])["depends_on"], [P["now"]])
        self.assertEqual(core.get_task(self.con, P["wait"])["status"], "blocked")
        self.assertIn(P["now"], self.ready())
        self.assertNotIn(P["wait"], self.ready())

    def test_merge_rewires_dependents_and_skips_cycle(self):
        # dup chờ z, z chờ keep: chuyển phụ thuộc của dup sang keep (keep chờ z) sẽ tạo vòng keep → z → keep
        _, T = self.plan("p", [{"key": "a", "title": "a"}, {"key": "keep", "title": "keep", "depends_on": ["a"]},
                               {"key": "z", "title": "z", "depends_on": ["keep"]},
                               {"key": "dup", "title": "dup", "depends_on": ["z"]},
                               {"key": "user", "title": "user", "depends_on": ["dup"]}])
        core.batch_tasks(self.con, [{"op": "merge", "task_id": T["dup"], "into": T["keep"]}], atomic=True)
        self.assertEqual(core.get_task(self.con, T["user"])["depends_on"], [T["keep"]])
        self.assertEqual(core.get_task(self.con, T["keep"])["depends_on"], [T["a"]])
        self.assertEqual(core.get_task(self.con, T["dup"])["status"], "cancelled")

    def test_supersede_moves_listed_cancels_rest_and_closes_plan(self):
        old, T = self.plan("old", [{"key": "x", "title": "x"}, {"key": "y", "title": "y"}])
        new, _ = self.plan("new", [{"key": "n", "title": "n"}])
        core.batch_tasks(self.con, [{"op": "supersede", "plan_id": old, "by": new, "move_open": [T["x"]]}],
                         atomic=True)
        p = core.get_plan(self.con, old)
        self.assertEqual((p["status"], p["superseded_by"]), ("closed", new))
        self.assertEqual(core.get_task(self.con, T["x"])["plan_id"], new)
        self.assertEqual(core.get_task(self.con, T["y"])["status"], "cancelled")

    def test_atomic_batch_rolls_back_structural_ops(self):
        a, T = self.plan("a", [{"key": "x", "title": "x"}])
        b, _ = self.plan("b", [{"key": "n", "title": "n"}])
        with self.assertRaises(core.TaskError):
            core.batch_tasks(self.con, [{"op": "move", "task_id": T["x"], "plan_id": b},
                                        {"op": "merge", "task_id": T["x"], "into": T["x"]}], atomic=True)
        self.assertEqual(core.get_task(self.con, T["x"])["plan_id"], a)

    def test_replan_records_diff_and_review_time_requires_rationale(self):
        a, T = self.plan("a", [{"key": "x", "title": "x"}])
        with self.assertRaises(core.TaskError):
            core.batch_tasks(self.con, [{"op": "update", "task_id": T["x"], "priority": 1}], replan={"plan_id": a})
        core.batch_tasks(self.con, [{"op": "update", "task_id": T["x"], "priority": 1}],
                         replan={"plan_id": a, "rationale": "user chốt ưu tiên x"})
        p = core.get_plan(self.con, a)
        self.assertIsNotNone(p["reviewed"])
        self.assertEqual(p["replans"][0]["changes"], [{"task": T["x"], "title": "x", "new": False,
                                                        "diff": {"priority": [2, 1]}}])


class Review(Base):
    def kinds(self, **kw):
        return {(f["kind"], f["task"] or f["plan"]): f for f in core.plan_review(self.con, **kw)["findings"]}

    def test_stuck_impact_counts_cross_plan_downstream_and_ignores_scheduled(self):
        a, T = self.plan("a", [{"key": "s", "title": "gửi sheet"}, {"key": "w", "title": "đợi xác minh"},
                               {"key": "d1", "title": "d1", "depends_on": ["s"]}])
        b, U = self.plan("b", [{"key": "d2", "title": "d2", "depends_on": [T["d1"]]}])
        self.finish(T["s"], "blocked", "chờ khách trả lời")
        self.finish(T["w"], "paused", wake="+2d")
        for t in (T["s"], T["w"]):
            self.age(t, 10)
        f = self.kinds()
        self.assertEqual(f[("stuck", T["s"])]["impact"], 2)  # d1 cùng plan + d2 ở plan khác
        self.assertNotIn(("stuck", T["w"]), f)

    def test_empty_plan_and_superseding_newer_plan_are_flagged(self):
        old, _ = self.plan("Webhook nhận dữ liệu VNPost về Mongo", [{"key": "x", "title": "x"}])
        done, D = self.plan("Pull VNPost API về Mongo raw", [{"key": "y", "title": "y"}])
        self.finish(D["y"], "done")
        f = self.kinds()
        self.assertIn(("plan_empty", done), f)
        self.assertIn(("overlap", old), f)
        self.assertNotIn(("plan_empty", old), f)

    def test_reviewed_overlap_hidden_until_either_plan_moves_again(self):
        a, _ = self.plan("Webhook nhận dữ liệu VNPost về Mongo", [{"key": "x", "title": "x"}])
        b, B = self.plan("Pull VNPost API về Mongo raw", [{"key": "y", "title": "y"}])
        self.assertIn(("overlap", a), self.kinds())
        core.mark_reviewed(self.con, a, note_msg="user: hai việc khác nhau")
        self.assertNotIn(("overlap", a), self.kinds())
        self.con.execute("UPDATE plans SET reviewed_at=reviewed_at-5 WHERE id=?", (core.pid(a),))  # diễn biến sau mốc
        core.note(self.con, B["y"], "đổi hướng")
        self.assertIn(("overlap", a), self.kinds())

    def test_review_hint_names_old_unreviewed_plan_until_marked_reviewed(self):
        a, _ = self.plan("a", [{"key": "x", "title": "x"}])
        self.assertIsNone(core.review_hint(self.con, "r"))
        self.age(a, 10)
        self.assertIn(a, core.review_hint(self.con, "r"))
        core.mark_reviewed(self.con, a)
        self.assertIsNone(core.review_hint(self.con, "r"))


class OnHold(Base):
    def test_on_hold_plan_leaves_queue_review_and_hint_until_reactivated(self):
        # plan hoãn MỚI HƠN plan đang chạy: không được coi là "plan mới đã thay hướng"
        b, _ = self.plan("Skill monyz cổng Velody mã nguồn mở", [{"key": "y", "title": "y"}])
        a, T = self.plan("Thu phí monyz qua cổng Velody", [{"key": "x", "title": "x"}])
        self.age(b, 11)
        self.age(a, 10)
        core.set_plan_status(self.con, a, "on_hold")
        self.assertNotIn(T["x"], self.ready())
        self.assertNotIn(a, core.review_hint(self.con, "r") or "")
        f = core.plan_review(self.con)["findings"]
        self.assertFalse([x for x in f if x["plan"] == a or a in (x.get("related") or [])])
        self.assertIn(a, [p["id"] for p in core.list_plans(self.con)])  # vẫn thấy để khỏi tạo trùng
        core.set_plan_status(self.con, a, "active")
        self.assertIn(T["x"], self.ready())


class Migration(unittest.TestCase):
    def test_old_db_gains_new_columns_and_keeps_rows(self):
        path = Path(_TMP) / "old.db"
        path.unlink(missing_ok=True)
        raw = sqlite3.connect(path)  # schema trước bản replan (thiếu cột hẹn giờ / rà soát)
        raw.executescript("""
            CREATE TABLE plans(id INTEGER PRIMARY KEY, title TEXT NOT NULL, goal TEXT, source TEXT, repo TEXT,
              status TEXT NOT NULL DEFAULT 'active', created_at REAL, updated_at REAL);
            CREATE TABLE tasks(id INTEGER PRIMARY KEY, plan_id INTEGER, parent_id INTEGER, key TEXT, title TEXT NOT NULL,
              description TEXT, acceptance TEXT, repo TEXT, scope TEXT DEFAULT '[]', priority INTEGER DEFAULT 2,
              status TEXT NOT NULL DEFAULT 'todo', progress INTEGER DEFAULT 0, owner TEXT, session_id TEXT,
              blocked_reason TEXT, summary TEXT, outputs TEXT DEFAULT '[]', created_at REAL, started_at REAL,
              updated_at REAL, finished_at REAL, last_event_at REAL);
            INSERT INTO plans(id,title,created_at) VALUES(1,'cũ',0);
            INSERT INTO tasks(id,plan_id,title,status) VALUES(1,1,'việc cũ','blocked');""")
        raw.commit()
        raw.close()
        con = core.connect(str(path))
        try:
            core.update_task(con, "T1", blocked_on="external", follow_up="+1d")
            t = core.get_task(con, "T1")
            self.assertEqual((t["title"], t["blocked_on"]), ("việc cũ", "external"))
            self.assertIsNone(core.get_plan(con, "P1")["superseded_by"])
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
