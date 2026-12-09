"""MCP server agent_tasks (stdio). Công cụ quản lý plan/task cho Claude Code."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

try:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server
except ImportError:  # mcp 2.x
    from mcp.server import MCPServer as _Server

from . import core

INSTRUCTIONS = """agent_tasks = sổ điều phối task chung của mọi phiên Claude Code (nhiều phiên/subagent chạy song song).
QUY TẮC BẮT BUỘC khi làm việc thuộc một plan/task:
1. Lên kế hoạch: từ research/plan → plan_create (task nhỏ, có key, depends_on, scope=đường dẫn file/thư mục sẽ sửa,
   acceptance). Task lớn chia task con bằng parent. Không tạo trùng: plan_list/task_list trước.
2. Chọn việc: task_next → chỉ làm task trong parallel_batch. Gọi task_start TRƯỚC khi sửa gì.
   Lỗi "đang do X làm" / "còn chờ" ⇒ KHÔNG ép, chọn task khác.
3. Đang làm: task_progress ở mỗi mốc quan trọng (xong phân tích, xong code, test pass/fail, commit, deploy),
   tối thiểu mỗi lượt trả lời có làm việc cho task.
4. Kết thúc: LUÔN gọi task_finish (done | failed | blocked | paused) với summary = kết quả + bằng chứng + bước tiếp.
   Không bao giờ dừng khi task của mình còn in_progress mà không cập nhật.
5. Giao subagent: truyền task_id cho subagent và yêu cầu nó tự task_start/task_progress/task_finish.
agent = nhãn người làm, ví dụ "main", "sub:<tên>"."""

mcp = _Server("agent_tasks", instructions=INSTRUCTIONS, log_level="WARNING")


def _con():
    return core.connect()


def _cur_project() -> str:
    p = core.resolve_project(os.getcwd())
    if p:
        return p["name"]
    g = core._git_root(Path(os.path.realpath(os.getcwd())))  # Codex/không có hook: tên thư mục gốc git
    return (g or Path(os.getcwd())).name


def _run(fn, *a, **kw) -> Any:
    con = _con()
    try:
        return fn(con, *a, **kw)
    except core.TaskError as e:
        return {"ok": False, "error": str(e)}
    finally:
        con.close()


@mcp.tool()
def plan_create(title: str, tasks: list[dict], goal: str | None = None, source: str | None = None,
                repo: str | None = None, agent: str = "main") -> dict:
    """Tạo plan + toàn bộ task một lần (nguyên tử).
    tasks: [{key, title, description?, acceptance?, parent?(key), depends_on?[key|"T12"], scope?[path],
    priority?(1 cao|2|3 thấp), repo?}]. source = đường dẫn file research/plan gốc.
    Trả về map key→id, các đợt song song (waves) và đợt sẵn sàng đầu tiên."""
    return _run(core.create_plan, title, goal, source, repo or _cur_project(), tasks, agent)


@mcp.tool()
def task_add(plan_id: str, tasks: list[dict], agent: str = "main") -> dict:
    """Thêm task (cùng định dạng plan_create) vào plan có sẵn; depends_on/parent nhận key mới hoặc "T<id>" cũ."""
    return _run(core.add_tasks, plan_id, tasks, agent)


@mcp.tool()
def task_update(task_id: str, title: str | None = None, description: str | None = None,
                acceptance: str | None = None, priority: int | None = None, scope: list[str] | None = None,
                parent: str | None = None, add_depends_on: list[str] | None = None,
                remove_depends_on: list[str] | None = None, agent: str = "main") -> dict:
    """Sửa nội dung/phụ thuộc/scope của task (không đổi trạng thái thực thi)."""
    return _run(core.update_task, task_id, agent, title=title, description=description, acceptance=acceptance,
                priority=priority, scope=scope, parent=parent, add_depends_on=add_depends_on,
                remove_depends_on=remove_depends_on)


@mcp.tool()
def plan_list(include_closed: bool = False) -> list[dict] | dict:
    """Danh sách plan + % hoàn thành."""
    return _run(core.list_plans, include_closed)


@mcp.tool()
def plan_close(plan_id: str, status: str = "closed") -> dict:
    """Đóng/lưu trữ plan (status: closed | active)."""
    return _run(core.set_plan_status, plan_id, status)


@mcp.tool()
def task_list(plan_id: str | None = None, status: list[str] | None = None, repo: str | None = None,
              owner: str | None = None) -> list[dict] | dict:
    """Liệt kê task (lọc theo plan/status/repo/owner)."""
    return _run(core.list_tasks, plan_id, status, repo, owner)


@mcp.tool()
def task_get(task_id: str) -> dict:
    """Chi tiết task: mô tả, acceptance, phụ thuộc, task con, 30 sự kiện gần nhất."""
    return _run(core.get_task, task_id)


@mcp.tool()
def task_next(plan_id: str | None = None, limit: int = 5, repo: str | None = None) -> dict:
    """Task sẵn sàng làm ngay. parallel_batch = các task chạy song song được (không đụng scope nhau
    và không đụng task đang chạy)."""
    return _run(core.ready_tasks, plan_id, limit, repo)


@mcp.tool()
def task_start(task_id: str, agent: str = "main", force: bool = False) -> dict:
    """Nhận task (nguyên tử): kiểm phụ thuộc, khoá owner. BẮT BUỘC gọi trước khi làm."""
    return _run(core.start_task, task_id, agent, None, force)


@mcp.tool()
def task_progress(task_id: str, message: str, percent: int | None = None, milestone: bool = False,
                  agent: str | None = None) -> dict:
    """Báo tiến độ ở mốc quan trọng. milestone=true cho mốc lớn (xong code, test pass, commit, deploy)."""
    return _run(core.progress_task, task_id, message, percent, milestone, agent)


@mcp.tool()
def task_finish(task_id: str, status: str, summary: str, outputs: list[str] | None = None,
                agent: str | None = None) -> dict:
    """Kết thúc lượt làm. status: done | failed | blocked | paused. summary bắt buộc (kết quả, bằng chứng,
    lý do chặn, bước tiếp theo). outputs: file/commit/MR/link. Trả về các task vừa được mở khoá."""
    return _run(core.finish_task, task_id, status, summary, outputs, agent)


@mcp.tool()
def task_set_status(task_id: str, status: str, reason: str | None = None, agent: str = "main") -> dict:
    """Điều phối thủ công: todo (mở lại/trả về hàng chờ), cancelled, blocked(+reason), done."""
    return _run(core.set_status, task_id, status, reason, agent)


@mcp.tool()
def task_note(task_id: str, message: str, agent: str = "main") -> dict:
    """Ghi chú vào nhật ký task (quyết định, phát hiện, ảnh hưởng tới task khác)."""
    return _run(core.note, task_id, message, agent)


@mcp.tool()
def report(plan_id: str | None = None) -> dict:
    """Báo cáo điều phối: tổng số, %, đang chạy (stale), cần chú ý (blocked/failed/paused), đợt song song tiếp."""
    return _run(core.report, plan_id)


@mcp.tool()
def dashboard_open(open_browser: bool = True) -> dict:
    """Mở dashboard: tự bật nếu chưa chạy, mở trình duyệt, trả về url. Dùng khi user nói "mở dashboard",
    "xem dashboard", "dashboard ở đâu". Luôn đưa url cho user (trình duyệt có thể không mở được trên máy từ xa)."""
    return core.ensure_dashboard(wait=5.0, open_browser=open_browser)


def main():
    mcp.run()


if __name__ == "__main__":
    main()
