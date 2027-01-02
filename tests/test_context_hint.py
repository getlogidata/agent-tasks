"""Test hành vi cho gợi ý dọn context. Chạy: python -m unittest discover -s tests -v"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="agent_tasks_test_")
os.environ["AGENT_TASKS_CONFIG"] = str(Path(_TMP) / "no-config.json")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_tasks import core  # noqa: E402

CFG = {"context_hint": True, "context_hint_soft": 150_000, "context_hint_hard": 200_000, "context_hint_idle": 100_000}


def turn(tokens, ts="2026-12-01T08:00:00.000Z", ttl="1h", **kw):
    """Một dòng assistant: context = 2 input + 1000 ghi cache + phần còn lại đọc cache."""
    usage = {"input_tokens": 2, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": tokens - 1002,
             "output_tokens": 999, "cache_creation": {f"ephemeral_{ttl}_input_tokens": 1000}}
    return {"type": "assistant", "isSidechain": kw.get("side", False), "timestamp": ts,
            "message": {"model": kw.get("model", "claude-opus-5-6"), "usage": usage}}


class ReadContext(unittest.TestCase):
    def setUp(self):
        self.path = Path(_TMP) / f"{self.id()}.jsonl"

    def write(self, *rows):
        self.path.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows), encoding="utf-8")
        return self.path

    def test_uses_last_main_turn_and_sums_input_read_write(self):
        r = core.read_context(self.write(turn(50_000), turn(180_000, ttl="5m"), turn(9_000, side=True),
                                         turn(1_002, model="<synthetic>"), {"type": "user", "message": "assistant"},
                                         '{"type":"assistant","mess'))
        self.assertEqual(r, {"tokens": 180_000, "ts": 1796112000.0, "ttl": 300})

    def test_unreadable_or_just_compacted_gives_none(self):
        self.assertIsNone(core.read_context(self.path))
        self.assertIsNone(core.read_context(None))
        self.assertIsNone(core.read_context(self.write("rác", '{"type":"assistant","message":{"usage":"?"}}')))
        self.assertIsNone(core.read_context(self.write(
            turn(300_000), {"type": "system", "subtype": "compact_boundary"})))

    def test_long_lines_across_chunks_but_never_past_the_limit(self):
        big = {"type": "user", "message": "x" * (core.TAIL_CHUNK * 2 + 17)}
        p = self.write(turn(180_000), big)
        self.assertEqual(core.read_context(p)["tokens"], 180_000)
        self.assertIsNone(core.read_context(p, max_bytes=core.TAIL_CHUNK))


class ContextRule(unittest.TestCase):
    def check(self, want, tokens, cfg=CFG, **kw):
        self.assertEqual(core.context_rule(tokens, cfg, **kw), want, (tokens, kw))

    def test_thresholds_after_finish(self):
        self.check(None, 149_000, ready=5, other_plan=True)
        self.check(None, 180_000, ready=1)
        self.check("clear", 180_000, ready=2)
        self.check("clear", 180_000, ready=1, other_plan=True)
        self.check("clear", 201_000, ready=1)
        self.check("done", 201_000, ready=0)

    def test_returning_user_only_when_cache_expired(self):
        self.check("idle", 110_000, event="prompt", expired=True)
        self.check(None, 99_000, event="prompt", expired=True)
        self.check(None, 300_000, event="prompt", ready=5)

    def test_silent_in_autopilot_while_holding_a_task_or_disabled(self):
        for event in ("finish", "prompt"):
            kw = dict(event=event, ready=5, expired=True)
            self.check(None, 300_000, autopilot=True, **kw)
            self.check(None, 300_000, held=True, **kw)
            self.check(None, 300_000, cfg={**CFG, "context_hint": False}, **kw)

    def test_repeats_only_after_50k_more_or_after_compact(self):
        self.check(None, 249_000, ready=5, last_hint=200_000)
        self.check("clear", 250_000, ready=5, last_hint=200_000)
        self.check("clear", 160_000, ready=5, last_hint=300_000)


class Hook(unittest.TestCase):
    """Chạy hooks.py thật qua stdin, như Claude Code gọi."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=_TMP))
        (self.dir / "config.json").write_text(json.dumps({"projects": [{"name": "r", "path": str(self.dir)}]}))
        self.env = {**os.environ, "AGENT_TASKS_CONFIG": str(self.dir / "config.json"),
                    "AGENT_TASKS_DB": str(self.dir / "t.db"), "AGENT_TASKS_DATA": str(self.dir)}
        self.con = core.connect(str(self.dir / "t.db"))
        core.create_plan(self.con, "p", repo="r", tasks=[{"title": f"t{i}"} for i in range(4)])
        core.start_task(self.con, "T1", "main")
        core.finish_task(self.con, "T1", "done", "xong việc")

    def tearDown(self):
        self.con.close()

    def hook(self, event, tokens=None, tool="task_finish", args=None, res=None, **kw):
        tr = self.dir / "s.jsonl"
        tr.write_text(json.dumps(turn(tokens)) if tokens else "hỏng", encoding="utf-8")
        data = {"cwd": str(self.dir), "session_id": "s", "transcript_path": str(tr),
                "tool_name": f"mcp__agent_tasks__{tool}", "tool_input": args or {"task_id": "T1"},
                "tool_response": [{"type": "text", "text": json.dumps(res or {"ok": True}, indent=2)}], **kw}
        p = subprocess.run([sys.executable, str(core.ROOT / "agent_tasks" / "hooks.py"), event], env=self.env,
                           input=json.dumps(data).encode(), capture_output=True, timeout=10)
        self.assertEqual((p.returncode, p.stderr), (0, b""))
        return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"] if p.stdout else None

    def test_finish_hints_once_above_threshold_with_next_task(self):
        self.assertIsNone(self.hook("post-tool", 120_000))
        self.assertIsNone(self.hook("post-tool"))
        h = self.hook("post-tool", 210_000)
        self.assertIn("210k", h)
        self.assertIn("T2", h)
        self.assertIsNone(self.hook("post-tool", 215_000))

    def test_only_successful_finish_outside_subagent(self):
        self.assertIsNone(self.hook("post-tool", 210_000, res={"ok": False, "error": "x"}))
        self.assertIsNone(self.hook("post-tool", 210_000, tool="task_progress"))
        self.assertIsNone(self.hook("post-tool", 210_000, agent_id="a1"))
        self.assertIsNone(self.hook("post-tool", 210_000, args={"task_id": "T1", "agent": "sub:x"}))

    def test_batch_counts_only_when_a_finish_succeeded(self):
        row = {"i": 0, "op": "finish", "task_id": "T1", "ok": False}
        self.assertIsNone(self.hook("post-tool", 210_000, tool="task_batch", res={"ok": False, "results": [row]}))
        self.assertIn("T2", self.hook("post-tool", 210_000, tool="task_batch",
                                      res={"ok": True, "results": [{**row, "ok": True}]}))

    def test_silent_while_session_holds_a_task_started_in_batch(self):
        core.start_task(self.con, "T2", "main")
        rows = [{"i": 0, "op": "finish", "task_id": "T1", "ok": True}, {"i": 1, "op": "start", "task_id": "T2", "ok": True}]
        self.assertIsNone(self.hook("post-tool", 210_000, tool="task_batch", res={"ok": True, "results": rows}))

    def test_silent_when_autopilot_run_is_not_bound_to_a_session_yet(self):
        core.autopilot_start(self.con, "P1")
        self.assertIsNone(self.hook("post-tool", 210_000))

    def test_autopilot_silent_while_running_then_hints_on_stop(self):
        core.autopilot_start(self.con, "P1", session_id="s")
        self.assertIsNone(self.hook("post-tool", 210_000))
        r = core.autopilot_stop(self.con, "cần người duyệt", run_id="R1")
        self.assertIn("T2", self.hook("post-tool", 210_000, tool="autopilot", args={"action": "stop"},
                                      tool_response=json.dumps({"result": r})))

    def test_prompt_hints_when_user_returns_after_cache_expired(self):
        self.assertIsNone(self.hook("prompt", 90_000))
        self.assertIn("cache", self.hook("prompt", 110_000))  # lượt mẫu ghi từ 2026-12-01


if __name__ == "__main__":
    unittest.main()
