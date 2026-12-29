"""Test hành vi cho task_get nhiều task một lần. Chạy: python -m unittest discover -s tests -v"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="agent_tasks_test_")
os.environ["AGENT_TASKS_CONFIG"] = str(Path(_TMP) / "no-config.json")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_tasks import core  # noqa: E402


class GetTasks(unittest.TestCase):
    def setUp(self):
        self.con = core.connect(str(Path(_TMP) / f"{self.id()}.db"))
        core.create_plan(self.con, "p", repo="r", tasks=[{"title": f"t{i}", "acceptance": f"a{i}"} for i in range(12)])

    def tearDown(self):
        self.con.close()

    def test_keeps_order_drops_duplicates_and_bad_ids_do_not_fail_the_rest(self):
        r = core.get_tasks(self.con, ["T3", "abc", "T1", "3", "T999"])
        self.assertEqual([(t["id"], t["acceptance"]) for t in r["tasks"]], [("T3", "a2"), ("T1", "a0")])
        self.assertEqual([e["task_id"] for e in r["errors"]], ["abc", "T999"])

    def test_over_limit_returns_rest_in_remaining(self):
        r = core.get_tasks(self.con, [f"T{i}" for i in range(1, 13)])
        self.assertEqual(len(r["tasks"]), 10)
        self.assertEqual(r["remaining"], ["T11", "T12"])

    def test_events_limits_to_most_recent(self):
        for i in range(8):
            core._event(self.con, 1, 1, "note", f"m{i}")
        self.assertEqual([e["message"] for e in core.get_tasks(self.con, ["T1"], events=2)["tasks"][0]["events"]],
                         ["m7", "m6"])
        self.assertEqual(core.get_task(self.con, "T1", events=-1)["events"], [])


if __name__ == "__main__":
    unittest.main()
