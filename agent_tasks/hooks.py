"""Hook Claude Code cho agent_tasks — ép quy trình cập nhật task. Chỉ dùng thư viện chuẩn.

Cách gọi (cấu hình ở ~/.claude/settings.json):  python3 <ROOT>/agent_tasks/hooks.py <event>
Chỉ có hiệu lực khi cwd nằm trong config.json → repos; ngoài đó im lặng.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_tasks import core  # noqa: E402

RULES = """[agent_tasks] Project "{name}" quản lý việc qua MCP agent_tasks (dashboard http://127.0.0.1:{port}).
Bắt buộc với mọi việc thuộc plan/task (không phải câu hỏi nhanh):
- Có research/plan mới → plan_create (task nhỏ, depends_on, scope, acceptance; task lớn chia task con).
- Trước khi sửa: task_next → task_start. Mốc quan trọng → task_progress. Kết thúc → task_finish(done|failed|blocked|paused, summary).
- Giao subagent: đưa task_id + yêu cầu subagent tự gọi task_start/progress/finish.
- Hook Stop sẽ chặn dừng nếu task bạn giữ còn in_progress mà lượt này chưa cập nhật."""


def out(obj):
    print(json.dumps(obj, ensure_ascii=False))


def status_brief(con, repo) -> str:
    lines = []
    mine = core.list_tasks(con, status=["in_progress", "paused", "blocked", "failed"], repo=repo)
    for t in mine[:12]:
        flag = " ⚠im lặng" if t["stale"] else ""
        lines.append(f"  {t['id']} [{t['status']}] {t['title']} — {t['owner'] or '-'} {t['progress']}%{flag}")
    nxt = core.ready_tasks(con, repo=repo, limit=5)["parallel_batch"]
    if nxt:
        lines.append("  Sẵn sàng: " + "; ".join(f"{t['id']} {t['title']}" for t in nxt))
    return ("Trạng thái task repo " + repo + ":\n" + "\n".join(lines)) if lines else ""


def payload(resp) -> dict:
    """Kết quả tool MCP: chuỗi JSON, hoặc list content block chứa chuỗi JSON; có thể bọc thêm {"result": …}."""
    if isinstance(resp, dict) and "content" in resp:
        resp = resp["content"]
    if isinstance(resp, list):
        resp = next((b.get("text") for b in resp if isinstance(b, dict) and b.get("type") == "text"), None)
    if isinstance(resp, str):
        try:
            resp = json.loads(resp)
        except ValueError:
            return {}
    if isinstance(resp, dict) and isinstance(resp.get("result"), dict):
        resp = resp["result"]
    return resp if isinstance(resp, dict) else {}


def finished_plan(con, tool, args, res) -> tuple[bool, int | None]:
    """Tool vừa chạy có phải điểm dừng tự nhiên không (xong task / dừng chạy liên tục) → (có, plan_id)."""
    task = run = None
    if tool.endswith("__task_finish") and res.get("ok"):
        task = args.get("task_id")
    elif tool.endswith("__task_batch"):
        task = next((r["task_id"] for r in reversed(res.get("results") or [])
                     if r.get("op") == "finish" and r.get("ok")), None)
    elif tool.endswith("__autopilot") and res.get("ok") and res.get("stopped"):
        run = res["stopped"][0]
    if task:
        r = con.execute("SELECT plan_id FROM tasks WHERE id=?", (core.tid(task),)).fetchone()
    elif run:
        r = con.execute("SELECT plan_id FROM autoruns WHERE id=?", (int(run.lstrip("R")),)).fetchone()
    else:
        return False, None
    return True, r["plan_id"] if r else None


def context_hint(con, data, sid, repo, cfg, event, plan_id=None) -> str | None:
    """Gợi ý dọn context. Subagent có context riêng và không /clear được → bỏ qua. Lỗi ở đây không được
    làm mất các lời nhắc khác của hook."""
    if data.get("agent_id") or str((data.get("tool_input") or {}).get("agent") or "").startswith("sub:"):
        return None
    try:
        return core.context_hint(con, sid, data.get("transcript_path"), repo, event, plan_id, cfg)
    except Exception as e:
        print(f"agent_tasks context_hint lỗi: {e}", file=sys.stderr)
        return None


def main():
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    data = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
    cfg = core.load_config()
    proj = core.resolve_project(data.get("cwd") or os.getcwd(), cfg)
    if not proj:
        return
    repo = proj["name"]
    sid = data.get("session_id") or "unknown"
    con = core.connect()

    if event == "session-start":
        core.session_touch(con, sid, data.get("cwd"), repo, turn=True, client="claude")
        try:
            core.ensure_dashboard(cfg)
        except Exception:
            pass
        ctx = RULES.format(name=repo, port=cfg.get("dashboard_port", 8765))
        brief = status_brief(con, repo)
        try:
            hint = core.review_hint(con, repo)
        except Exception:
            hint = None
        if hint:
            brief = (brief + "\n" if brief else "") + hint
        out({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                    "additionalContext": ctx + ("\n" + brief if brief else "")}})

    elif event == "prompt":
        core.session_touch(con, sid, data.get("cwd"), repo, turn=True, client="claude")
        held = core.session_tasks(con, sid)
        msgs = []
        if held:
            ids = ", ".join(f"T{r['id']}" for r in held)
            msgs.append(f"[agent_tasks] Phiên này đang giữ {ids} (in_progress). "
                        "Cập nhật task_progress/task_finish trước khi kết thúc lượt.")
        auto = core.autopilot_brief(con, sid)
        if auto:
            msgs.append(auto)
        hint = context_hint(con, data, sid, repo, cfg, "prompt")
        if hint:
            msgs.append(hint)
        if msgs:
            out({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n".join(msgs)}})

    elif event == "post-tool":
        tool = data.get("tool_name", "")
        resp = data.get("tool_response")
        txt = json.dumps(resp, ensure_ascii=False) if not isinstance(resp, str) else resp
        core.session_touch(con, sid, data.get("cwd"), repo, client="claude")
        if tool.endswith("__task_start") and '"ok": false' not in txt and '"ok":false' not in txt:
            task_id = (data.get("tool_input") or {}).get("task_id")
            if task_id:
                core.bind_session(con, task_id, sid)
        elif tool.endswith("__task_batch"):
            for r in payload(resp).get("results") or []:
                if r.get("op") == "start" and r.get("ok"):
                    core.bind_session(con, r["task_id"], sid)
        elif tool.endswith("__autopilot") and "run_id" in txt:
            import re  # tool_response có thể là JSON lồng trong content block (ngoặc kép bị escape)
            m = re.search(r'run_id\W+(R\d+)', txt)
            if m:
                core.autopilot_bind(con, m.group(1), sid)
        elif tool in ("Edit", "Write", "NotebookEdit", "MultiEdit"):
            with core.tx(con):
                con.execute("UPDATE sessions SET edited_at=? WHERE session_id=?", (core.now(), sid))
        if tool.startswith("mcp__"):
            hit, plan_id = finished_plan(con, tool, data.get("tool_input") or {}, payload(resp))
            hint = context_hint(con, data, sid, repo, cfg, "finish", plan_id) if hit else None
            if hint:
                out({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": hint}})

    elif event in ("stop", "subagent-stop"):
        if data.get("stop_hook_active"):
            # đang chạy tiếp do hook chặn: chỉ xét chạy liên tục (có chống lặp riêng trong autopilot_check_stop)
            if event == "stop":
                reason = core.autopilot_check_stop(con, sid)
                if reason:
                    out({"decision": "block", "reason": reason})
            return
        s = con.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone()
        turn_ts = (s["turn_started_at"] if s else None) or 0
        stale = [r for r in core.session_tasks(con, sid) if (r["last_event_at"] or 0) < turn_ts]
        if stale:
            ids = ", ".join(f"T{r['id']} ({r['title']})" for r in stale)
            out({"decision": "block", "reason":
                 f"[agent_tasks] Task bạn giữ còn in_progress nhưng lượt này chưa cập nhật: {ids}. "
                 "Gọi task_progress (nếu còn làm tiếp, ghi rõ đang chờ gì) hoặc task_finish "
                 "(done|failed|blocked|paused + summary) rồi mới dừng."})
            return
        if proj["strict"] and s and (s["edited_at"] or 0) > turn_ts:
            touched = con.execute("SELECT 1 FROM tasks WHERE session_id=? AND last_event_at>=? LIMIT 1",
                                  (sid, turn_ts)).fetchone()
            if not touched:
                out({"decision": "block", "reason":
                     "[agent_tasks] Lượt này có sửa file nhưng không gắn task nào. Nếu là việc thuộc plan: "
                     "task_start/plan_create rồi task_finish. Nếu chỉ là sửa lặt vặt: nói rõ một câu rồi dừng."})
                return
        if event == "stop":
            reason = core.autopilot_check_stop(con, sid)
            if reason:
                out({"decision": "block", "reason": reason})

    elif event == "session-end":
        core.autopilot_end_session(con, sid)
        core.session_end(con, sid, "hook", "phiên Claude kết thúc khi task còn in_progress (hook tự chuyển)")


if __name__ == "__main__":
    # Claude Code đọc output hook theo UTF-8; Windows mặc định cp1252 sẽ vỡ tiếng Việt
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    try:
        main()
    except Exception as e:  # hook không bao giờ được làm hỏng phiên Claude
        print(f"agent_tasks hook lỗi: {e}", file=sys.stderr)
    sys.exit(0)
