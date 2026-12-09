"""Hook Claude Code cho agent_tasks — ép quy trình cập nhật task. Chỉ dùng thư viện chuẩn.

Cách gọi (cấu hình ở ~/.claude/settings.json):  python3 <ROOT>/agent_tasks/hooks.py <event>
Chỉ có hiệu lực khi cwd nằm trong config.json → repos; ngoài đó im lặng.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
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


def ensure_dashboard(cfg):
    port = int(cfg.get("dashboard_port", 8765))
    with socket.socket() as s:
        s.settimeout(0.2)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return
    root = Path(__file__).resolve().parent.parent
    core.DATA_DIR.mkdir(parents=True, exist_ok=True)
    log = open(core.DATA_DIR / "dashboard.log", "a", encoding="utf-8")
    if os.name == "nt":  # Windows: tách hẳn khỏi tiến trình hook, không mở cửa sổ console
        detach = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                  | subprocess.CREATE_NO_WINDOW}
    else:
        detach = {"start_new_session": True}
    subprocess.Popen([sys.executable, "-m", "agent_tasks.dashboard"], cwd=root, stdout=log, stderr=log,
                     stdin=subprocess.DEVNULL, **detach)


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
        core.session_touch(con, sid, data.get("cwd"), repo, turn=True)
        try:
            ensure_dashboard(cfg)
        except Exception:
            pass
        ctx = RULES.format(name=repo, port=cfg.get("dashboard_port", 8765))
        brief = status_brief(con, repo)
        out({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                    "additionalContext": ctx + ("\n" + brief if brief else "")}})

    elif event == "prompt":
        core.session_touch(con, sid, data.get("cwd"), repo, turn=True)
        held = core.session_tasks(con, sid)
        if held:
            ids = ", ".join(f"T{r['id']}" for r in held)
            out({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                        "additionalContext": f"[agent_tasks] Phiên này đang giữ {ids} (in_progress). "
                                        "Cập nhật task_progress/task_finish trước khi kết thúc lượt."}})

    elif event == "post-tool":
        tool = data.get("tool_name", "")
        resp = data.get("tool_response")
        txt = json.dumps(resp, ensure_ascii=False) if not isinstance(resp, str) else resp
        core.session_touch(con, sid, data.get("cwd"), repo)
        if tool.endswith("__task_start") and '"ok": false' not in txt and '"ok":false' not in txt:
            task_id = (data.get("tool_input") or {}).get("task_id")
            if task_id:
                core.bind_session(con, task_id, sid)
        elif tool in ("Edit", "Write", "NotebookEdit", "MultiEdit"):
            with core.tx(con):
                con.execute("UPDATE sessions SET edited_at=? WHERE session_id=?", (core.now(), sid))

    elif event in ("stop", "subagent-stop"):
        if data.get("stop_hook_active"):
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

    elif event == "session-end":
        held = core.session_tasks(con, sid)
        for r in held:
            core.finish_task(con, r["id"], "paused", "phiên Claude kết thúc khi task còn in_progress (hook tự chuyển)",
                             actor="hook", session_id=sid)
        core.session_touch(con, sid, status="ended")


if __name__ == "__main__":
    # Claude Code đọc output hook theo UTF-8; Windows mặc định cp1252 sẽ vỡ tiếng Việt
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    try:
        main()
    except Exception as e:  # hook không bao giờ được làm hỏng phiên Claude
        print(f"agent_tasks hook lỗi: {e}", file=sys.stderr)
    sys.exit(0)
