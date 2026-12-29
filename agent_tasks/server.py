"""MCP server agent_tasks (stdio). Công cụ quản lý plan/task cho Claude Code và Codex."""
from __future__ import annotations

import os
import subprocess
import sys
import time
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
6. Động tới ≥2 task cùng lúc (dời hạn, đổi trạng thái, đóng loạt, ghi chú…) → MỘT lần task_batch, không gọi lặp.
7. User bảo "chạy liên tục / chạy hết plan / làm tới khi cần tôi" → autopilot(action="start", plan_id, allow=…) rồi
   làm liên tiếp các task, KHÔNG dừng hỏi giữa task; chỉ dừng ở điểm cần người → autopilot(action="stop", reason).
8. User bảo "replan / rà soát plan / dọn plan" → plan_review (chỉ đọc) → cập nhật bối cảnh → đề xuất, user chốt →
   áp dụng bằng 1 task_batch.
9. User bảo "rà soát hôm nay / hôm nay cần làm gì / việc cần làm hôm nay" → today (chỉ đọc, đúng danh sách trên
   dashboard) → đối chiếu thực tế → đề xuất, user chốt → ghi bằng 1 task_batch.
agent =nhãn người làm, ví dụ "main", "sub:<tên>".
PHÂN BIỆT 2 nghĩa của "update/cập nhật":
- "update version agent-tasks", "update/upgrade/cập nhật/nâng cấp agent-tasks" (tên phần mềm, không kèm mã task/plan), "cài bản mới agent-tasks",
  "pull agent-tasks mới" = NÂNG CẤP PHẦN MỀM → gọi upgrade_software. KHÔNG sửa task nào.
- "cập nhật task T12", "update tiến độ", "báo cáo task", "cập nhật trạng thái" = TRẠNG THÁI TASK →
  task_progress / task_finish / task_update(status=…) / report.
Không rõ nghĩa nào → hỏi lại 1 câu, không đoán."""

mcp = _Server("agent_tasks", instructions=INSTRUCTIONS, log_level="WARNING")


def _con():
    return core.connect()


def _cur_project() -> str:
    p = core.resolve_project(os.getcwd())
    if p:
        return p["name"]
    g = core._git_root(Path(os.path.realpath(os.getcwd())))  # Codex/không có hook: tên thư mục gốc git
    return (g or Path(os.getcwd())).name


# ── Phiên của client không có hook (Codex...) ──
# Claude Code ghi phiên qua hook (session_id của Claude). Client khác không có hook nên chính MCP server ghi:
# mỗi tiến trình stdio = một phiên `mcp-<pid>-<giờ bật>`, nhãn client lấy từ clientInfo lúc bắt tay MCP.
_SID = f"mcp-{os.getpid()}-{int(time.time()) % 100000}"
_CLIENT: str | None = None  # "claude" | "codex" | tên client khác; None = chưa biết


def _client_kind(name: str) -> str:
    n = (name or "").lower()
    return "claude" if "claude" in n else "codex" if "codex" in n else (n or "unknown")


def _detect_client() -> str | None:
    global _CLIENT
    if _CLIENT is None:
        try:
            info = mcp.get_context().session.client_params.clientInfo
            _CLIENT = _client_kind(info.name)
        except Exception:  # ngoài request / bản mcp khác: không ghi phiên, không làm hỏng tool
            return None
    return _CLIENT


def _sid() -> str | None:
    """session_id gắn vào task/sự kiện: chỉ cho client không có hook (Claude đã có hook gắn)."""
    c = _detect_client()
    return _SID if c and c != "claude" else None


def _touch(con) -> None:
    if _sid():
        cwd = os.path.realpath(os.getcwd())
        core.session_touch(con, _SID, cwd, _cur_project(), client=_CLIENT)


def _run(fn, *a, **kw) -> Any:
    con = _con()
    try:
        try:
            _touch(con)
        except Exception:
            pass
        return fn(con, *a, **kw)
    except core.TaskError as e:
        return {"ok": False, "error": str(e)}
    finally:
        con.close()


@mcp.tool()
def plan_create(title: str, tasks: list[dict], goal: str | None = None, source: str | None = None,
                repo: str | None = None, context: str | None = None, docs: list[str] | None = None,
                due: str | None = None, agent: str = "main") -> dict:
    """Tạo plan + toàn bộ task một lần (nguyên tử).
    tasks: [{key, title, description?, acceptance?, parent?(key), depends_on?[key|"T12"], scope?[path],
    priority?(1 cao|2|3 thấp), repo?, assignee?("agent" mặc định | "human"), docs?[path|url],
    start?(bắt đầu dự kiến, cùng định dạng due; chỉ ngày = 00:00), due?("YYYY-MM-DD" | "YYYY-MM-DD HH:MM" | "DD/MM";
    chỉ ngày = hết ngày đó, giờ VN)}].
    start/due = ngày bắt đầu dự kiến / hạn chót khi user/tài liệu có nêu (đừng tự bịa) — Gantt vẽ kế hoạch start→due; task con không có hạn riêng thì theo hạn của task cha.
    assignee = ai làm: "agent" (AI Agent) hoặc "human" (Người — việc agent không tự làm được: duyệt, đăng nhập,
    cấp quyền, quyết định, thao tác tay…). docs = tài liệu sinh ra task / liên quan để rà soát (spec, plan,
    research, issue, link). source = đường dẫn file research/plan gốc.
    Thông tin plan (hiện ở drawer "Chi tiết plan" trên dashboard): goal = mục tiêu / kết quả mong muốn (1–3 câu);
    context = bối cảnh: vì sao làm, hiện trạng, ràng buộc, quyết định đã chốt (markdown ngắn);
    docs = tài liệu liên quan của cả plan (file .md, thư mục, link) — ngoài source.
    due = deadline của cả plan (cùng định dạng due của task) khi user/tài liệu có nêu.
    Trả về map key→id, các đợt song song (waves) và đợt sẵn sàng đầu tiên."""
    return _run(core.create_plan, title, goal, source, repo or _cur_project(), tasks, agent, context, docs, due)


@mcp.tool()
def task_add(plan_id: str, tasks: list[dict], agent: str = "main") -> dict:
    """Thêm task (cùng định dạng plan_create) vào plan có sẵn; depends_on/parent nhận key mới hoặc "T<id>" cũ."""
    return _run(core.add_tasks, plan_id, tasks, agent)


@mcp.tool()
def task_update(task_id: str, title: str | None = None, description: str | None = None,
                acceptance: str | None = None, priority: int | None = None, scope: list[str] | None = None,
                parent: str | None = None, add_depends_on: list[str] | None = None,
                remove_depends_on: list[str] | None = None, assignee: str | None = None,
                docs: list[str] | None = None, add_docs: list[str] | None = None, due: str | None = None,
                start: str | None = None, status: str | None = None, reason: str | None = None,
                blocked_on: str | None = None, follow_up: str | None = None, wake: str | None = None,
                agent: str = "main") -> dict:
    """Sửa nội dung/phụ thuộc/scope của task. status = điều phối tay: todo (mở lại / trả về hàng chờ) · cancelled ·
    blocked (+reason) · done — KHÔNG dùng thay task_start/task_finish khi chính agent làm task.
    assignee: "agent" | "human". docs: thay toàn bộ danh sách tài liệu liên quan; add_docs: thêm vào.
    due: hạn chót "YYYY-MM-DD [HH:MM]" | "DD/MM"; "" = xoá hạn. Hạn đang ghi trong tiêu đề ("hạn 25/12") → chuyển
    sang due khi động tới task đó. start: ngày bắt đầu dự kiến (cùng định dạng due); "" = xoá.
    Task blocked: blocked_on = external (chờ khách/bên ngoài) | human | tech; follow_up = ngày nhắc lại bên được chờ
    (trước ngày đó không nhắc ở Cần chú ý). wake = hẹn giờ task paused/blocked tự về hàng chờ (việc theo dõi /
    xác minh sau N ngày). follow_up/wake nhận "+2d" | "+12h" | "YYYY-MM-DD [HH:MM]"; "" = xoá."""
    f = dict(title=title, description=description, acceptance=acceptance, priority=priority, scope=scope,
             parent=parent, add_depends_on=add_depends_on, remove_depends_on=remove_depends_on, assignee=assignee,
             docs=docs, add_docs=add_docs, due=due, start=start, blocked_on=blocked_on, follow_up=follow_up,
             wake=wake)

    def go(con):
        res = core.update_task(con, task_id, agent, **f) if any(v is not None for v in f.values()) else None
        if status is not None:
            res = core.set_status(con, task_id, status, reason, agent)
        return res if res is not None else core.get_task(con, task_id)
    return _run(go)


@mcp.tool()
def plan_list(include_closed: bool = False) -> list[dict] | dict:
    """Danh sách plan + % hoàn thành."""
    return _run(core.list_plans, include_closed)


@mcp.tool()
def plan_get(plan_id: str) -> dict:
    """Chi tiết plan: mục tiêu, bối cảnh, tài liệu, nguồn, metadata, thống kê task, đợt song song, mốc thời gian."""
    return _run(core.get_plan, plan_id)


@mcp.tool()
def plan_update(plan_id: str, title: str | None = None, goal: str | None = None, context: str | None = None,
                source: str | None = None, docs: list[str] | None = None, add_docs: list[str] | None = None,
                due: str | None = None, repo: str | None = None, status: str | None = None,
                reviewed: bool = False, agent: str = "main") -> dict:
    """Sửa thông tin plan: title, goal (mục tiêu), context (bối cảnh), source (file plan gốc);
    status = "closed" (đóng/lưu trữ plan) | "on_hold" (hoãn: task không vào task_next, không bị nhắc/rà soát; plan
    vẫn hiện trong plan_list) | "active" (mở lại);
    docs = thay toàn bộ tài liệu liên quan, add_docs = thêm vào; due = deadline cả plan. "" = xoá trường đó.
    repo = chuyển plan sang project khác (task của plan đi theo). Đổi tên cả project thì dùng project_rename.
    reviewed=true: ghi nhận đã rà soát plan (replan xong / rà soát mà không cần đổi gì) → reviewed_at = bây giờ."""
    if status is not None and status not in core.PLAN_STATUSES:
        return {"ok": False, "error": "status phải là closed | on_hold | active"}

    def go(con):
        if status is not None:
            core.set_plan_status(con, plan_id, status)
        if reviewed:
            core.mark_reviewed(con, plan_id, agent)
        return core.update_plan(con, plan_id, agent, title=title, goal=goal, context=context, source=source,
                                docs=docs, add_docs=add_docs, due=due, repo=repo)
    return _run(go)


@mcp.tool()
def project_list() -> list[dict] | dict:
    """Danh sách project: tên, thư mục, nguồn tên (config | db), số plan/plan mở/task mở.
    Tên project lấy theo: .agent_tasks.json (name) → config.projects[].name → tên thư mục gốc git."""
    return _run(core.list_projects)


@mcp.tool()
def project_add(name: str, path: str | None = None, marker: bool = False, strict: bool | None = None) -> dict:
    """Tạo/khai báo project: gắn tên cho thư mục path (mặc định thư mục hiện tại) để plan tạo từ đó mang tên này.
    marker=false (mặc định): ghi config của máy này; marker=true: ghi .agent_tasks.json trong thư mục (commit cho cả
    team). Thư mục đã khai báo → thay tên (KHÔNG đổi plan cũ — đổi tên cả plan cũ dùng project_rename)."""
    return _run(core.add_project, name, path, marker, strict)


@mcp.tool()
def project_rename(old: str, new: str, merge: bool = False, path: str | None = None, agent: str = "main") -> dict:
    """Đổi tên project: sửa mọi plan/task/phiên đang mang tên old + tên trong config / .agent_tasks.json để plan
    tạo sau cũng mang tên mới. new đã tồn tại → lỗi, trừ khi merge=true (gộp vào project đó).
    path = thư mục của project (chỉ cần khi project chưa có plan/phiên nào nên không tự tìm ra thư mục)."""
    return _run(core.rename_project, old, new, merge, agent, path)


@mcp.tool()
def project_info(name: str | None = None) -> dict:
    """Chi tiết project (giống drawer project trên dashboard): mô tả, các đường dẫn + trạng thái áp dụng
    (ok | global_missing = chưa cài hook/MCP | disabled = repo tự tắt hook/MCP | claimed = đường dẫn đang thuộc
    project khác | undeclared = phiên từng chạy ở đây nhưng chưa khai báo | missing = thư mục không còn),
    plan/task, phiên gần nhất. name mặc định = project của thư mục hiện tại."""
    return _run(core.project_info, name or _cur_project())


@mcp.tool()
def project_update(name: str, description: str | None = None, add_path: str | None = None,
                   remove_path: str | None = None, marker: bool = False, strict: bool | None = None) -> dict:
    """Sửa project: description = mô tả (làm gì, cho ai, stack chính — vài câu; "" = xoá).
    add_path = thêm một đường dẫn (một project có thể có nhiều: worktree ngoài repo, monorepo, backend/frontend
    tách repo…); marker=true ghi .agent_tasks.json trong thư mục đó (commit cho cả team), mặc định ghi config máy
    này; strict áp cho đường dẫn đó. remove_path = bỏ một đường dẫn khỏi config máy này (.agent_tasks.json trong
    repo thì chỉ báo để xoá tay). Trả về thông tin project kèm danh sách đường dẫn + trạng thái."""
    def go(con):
        out = {}
        if add_path:
            out["added"] = core.project_path_add(con, name, add_path, marker, strict)
        if remove_path:
            out["removed"] = core.project_path_remove(con, name, remove_path)
        return {**core.update_project(con, name, description), **out}
    return _run(go)


@mcp.tool()
async def project_install(name: str | None = None, paths: list[str] | None = None, codex: bool = False,
                          dry_run: bool = False, marker: bool = False) -> dict:
    """Kiểm + sửa để project chạy được với agent_tasks: khai báo các đường dẫn trong paths chưa thuộc project,
    cài lại hook/MCP/skill cho Claude Code khi thiếu (codex=true: cả Codex) bằng install.py (có backup
    ~/.claude/settings.json). Repo tự tắt hook/MCP (disableAllHooks, /mcp disable) chỉ được BÁO trong warnings,
    không tự sửa. dry_run=true: chỉ liệt kê việc sẽ làm. name mặc định = project của thư mục hiện tại."""
    import asyncio
    return await asyncio.to_thread(_run, core.project_install, name or _cur_project(), paths, codex, dry_run, marker)


@mcp.tool()
def system_info() -> dict:
    """Tình trạng agent_tasks trên máy này: phiên bản (version, commit, chậm hơn GitHub?), MCP/hook/skill của
    Claude Code và Codex, DB (vị trí, dung lượng, số bản ghi), config, dashboard, project. status: ok|warn|err."""
    return _run(core.system_info)


@mcp.tool()
def task_list(plan_id: str | None = None, status: list[str] | None = None, repo: str | None = None,
              owner: str | None = None) -> list[dict] | dict:
    """Liệt kê task (lọc theo plan/status/repo/owner)."""
    return _run(core.list_tasks, plan_id, status, repo, owner)


@mcp.tool()
def task_get(task_id: str | None = None, task_ids: list[str] | None = None, events: int | None = None) -> dict:
    """Chi tiết task: mô tả, acceptance, phụ thuộc, task con, sự kiện gần nhất.
    Xem ≥2 task → MỘT lần task_ids=["T12","T13"], không gọi lặp; tối đa 10 task/lần, trả {tasks, errors (mã sai),
    remaining (phần dư → gọi tiếp)}. events = số sự kiện mỗi task (mặc định 30 với task_id, 5 với task_ids)."""
    if task_ids:
        ids = ([task_id] if task_id else []) + task_ids
        return _run(core.get_tasks, ids, 5 if events is None else events)
    if not task_id:
        return {"ok": False, "error": "cần task_id hoặc task_ids"}
    return _run(core.get_task, task_id, 30 if events is None else events)


@mcp.tool()
def task_next(plan_id: str | None = None, limit: int = 5, repo: str | None = None) -> dict:
    """Task sẵn sàng làm ngay. parallel_batch = các task chạy song song được (không đụng scope nhau
    và không đụng task đang chạy). Không gồm task của Người (assignee=human). Cùng ưu tiên: hạn gần trước.
    Gọi không có plan_id: có thể kèm review_hint = plan của project nên replan (chỉ báo user, không tự rà soát)."""
    def go(con):
        res = core.ready_tasks(con, plan_id, limit, repo)
        if not plan_id:
            try:
                hint = core.review_hint(con, repo or _cur_project())
            except Exception:
                hint = None
            if hint:
                res["review_hint"] = hint
        return res
    return _run(go)


@mcp.tool()
def task_start(task_id: str, agent: str = "main", force: bool = False) -> dict:
    """Nhận task (nguyên tử): kiểm phụ thuộc, khoá owner. BẮT BUỘC gọi trước khi làm."""
    return _run(core.start_task, task_id, agent, _sid(), force)


@mcp.tool()
def task_progress(task_id: str, message: str, percent: int | None = None, milestone: bool = False,
                  agent: str | None = None) -> dict:
    """Báo tiến độ ở mốc quan trọng. milestone=true cho mốc lớn (xong code, test pass, commit, deploy)."""
    return _run(core.progress_task, task_id, message, percent, milestone, agent, _sid())


@mcp.tool()
def task_finish(task_id: str, status: str, summary: str, outputs: list[str] | None = None,
                why: str | None = None, action: str | None = None, blocked_on: str | None = None,
                follow_up: str | None = None, wake: str | None = None, agent: str | None = None) -> dict:
    """Kết thúc lượt làm. status: done | failed | blocked | paused. summary bắt buộc (kết quả, bằng chứng,
    lý do chặn, bước tiếp theo). outputs: file/commit/MR/link. Trả về các task vừa được mở khoá.
    Khi blocked/failed: NÊN có why (tại sao — 1 câu, người không đọc code vẫn hiểu) và action (cần làm gì /
    phương án cần chốt, ngắn gọn) → hiện ở mục Cần chú ý của dashboard; tự đóng khi task đổi trạng thái.
    Chờ khách/bên ngoài: blocked + blocked_on="external" + follow_up="+3d" (ngày nhắc lại).
    Việc theo dõi/xác minh sau N giờ/ngày: paused + wake="+1d" (tự về hàng chờ đúng hẹn) — đừng paused vô thời hạn."""
    res = _run(core.finish_task, task_id, status, summary, outputs, agent, _sid(), why, action, blocked_on,
               follow_up, wake)
    return _with_autopilot(res, task_id)


def _with_autopilot(res: dict, task_id: str | None = None, plan_id: str | None = None) -> dict:
    """Plan đang chạy liên tục → đính `autopilot` (task kế tiếp / nên dừng) vào kết quả để agent đi tiếp ngay."""
    if not isinstance(res, dict) or res.get("ok") is False:
        return res
    con = _con()
    try:
        if task_id and not plan_id:
            plan_id = con.execute("SELECT plan_id FROM tasks WHERE id=?", (core.tid(task_id),)).fetchone()[0]
        hint = core.autopilot_hint(con, plan_id)
        if hint:
            res["autopilot"] = hint
    except Exception:
        pass
    finally:
        con.close()
    return res


@mcp.tool()
def task_note(task_id: str, message: str, agent: str = "main") -> dict:
    """Ghi chú vào nhật ký task (quyết định, phát hiện, ảnh hưởng tới task khác)."""
    return _run(core.note, task_id, message, agent)


@mcp.tool()
def task_batch(ops: list[dict], atomic: bool = False, replan: dict | None = None, agent: str = "main") -> dict:
    """Cập nhật NHIỀU task trong MỘT lần gọi — dùng thay cho gọi lặp task_update/task_finish/
    task_progress/task_note/task_start khi động tới ≥2 task.
    ops: [{op, task_id: "T12" | task_ids: ["T12","T13"], ...trường của op, agent?}]
      update     : title, description, acceptance, priority, scope, parent, add_depends_on, remove_depends_on,
                   assignee, docs, add_docs, due, start, blocked_on, follow_up, wake   (như task_update)
      set_status : status, reason                          (như task_update(status=…))
      finish     : status, summary, outputs, why, action, blocked_on, follow_up, wake   (như task_finish)
      progress   : message, percent, milestone             (như task_progress)
      note       : message                                 (như task_note)
      start      : force                                   (như task_start)
    Thao tác cấu trúc (replan — trình user chốt trước, nên atomic=true):
      split      : parts:[{key?, title, …như task; blocked_reason?+blocked_on?+follow_up? = phần đang chờ}],
                   downstream_to?(key | số thứ tự | "last" = phần mà task phía sau thật sự cần), reason
                   → task gốc thành task cha của các phần
      merge      : into:"T5", reason   → task trùng bị huỷ "gộp vào T5", phụ thuộc + task đang chờ nó chuyển sang T5
      move       : plan_id (plan đích), parent?, reason   → kèm task con, giữ phụ thuộc
      supersede  : plan_id (plan cũ), by (plan mới), move_open? (true | ["T12",…]), reason — KHÔNG cần task_id
                   → chuyển task còn cần sang plan mới, huỷ phần còn lại, đóng plan cũ (superseded_by)
    task_ids = áp cùng thao tác cho nhiều task (vd. dời hạn 5 task, huỷ cả loạt). Lệnh chạy theo thứ tự.
    atomic=false (mặc định): lệnh lỗi được bỏ qua, phần còn lại vẫn ghi; atomic=true: một lỗi → không ghi gì.
    Trường lạ / op sai bị từ chối trước khi ghi bất cứ gì. Trả về results từng lệnh + unlocked.
    replan = {plan_id, rationale}: lượt replan ĐÃ ĐƯỢC USER CHỐT → ghi lịch sử replan (lý do + trước/sau từng task,
    xem ở plan_get(...).replans) và đặt reviewed_at của plan."""
    res = _run(core.batch_tasks, ops, atomic, agent, _sid(), replan)
    fin = next((o.get("task_id") or (o.get("task_ids") or [None])[0] for o in ops
                if isinstance(o, dict) and o.get("op") == "finish"), None)
    return _with_autopilot(res, fin) if fin else res


@mcp.tool()
def autopilot(action: str, plan_id: str | None = None, repo: str | None = None, allow: str | None = None,
              reason: str | None = None, run_id: str | None = None, include_ended: bool = False,
              agent: str = "main") -> dict | list[dict]:
    """CHẠY LIÊN TỤC: agent làm hết task agent sẵn sàng của plan (task_next → task_start → task_finish → …), không
    dừng hỏi giữa các task; hook Stop chặn dừng lượt khi plan còn task sẵn sàng. Dùng khi user nói "chạy liên tục",
    "chạy hết plan", "làm tới khi cần tôi", "auto/autopilot".
    action="start": plan_id (bỏ trống + repo = mọi plan của project); allow = những gì user cho làm không cần hỏi,
      ghi đúng lời user (vd. "commit + push main; không deploy") — không tự nới rộng. Trả về run_id.
    action="stop": reason bắt buộc (dừng vì sao / cần người làm gì); run_id hoặc plan_id để chỉ rõ lượt. Gọi khi tới
      điểm cần người: hết task agent làm được · cần xác nhận hành động khó đảo ngược/ra bên ngoài ngoài allow ·
      quyết định của user · đăng nhập/thao tác tay.
    action="status": các lượt đang bật (include_ended=true: cả lượt đã dừng + lý do)."""
    if action == "start":
        return _run(core.autopilot_start, plan_id, repo, allow, agent, _sid())
    if action == "stop":
        return _run(core.autopilot_stop, reason, run_id, plan_id, agent, _sid())
    if action == "status":
        return _run(core.autopilot_status, include_ended)
    return {"ok": False, "error": "action phải là start | stop | status"}


@mcp.tool()
def alert_raise(what: str, why: str, action: str, task_id: str | None = None, plan_id: str | None = None,
                agent: str = "main") -> dict:
    """Đưa 1 mục lên 'Cần chú ý' cho người điều phối — việc cần user quyết/làm mà không chặn hẳn task.
    Viết thật ngắn, dễ hiểu: what = cái gì (vấn đề), why = tại sao phải làm, action = cần làm gì / các phương án
    cần chốt (A/B…). Tự đóng khi task xong/huỷ; đóng sớm bằng alert_resolve."""
    return _run(core.raise_alert, what, why, action, task_id, plan_id, agent)


@mcp.tool()
def alert_resolve(alert_id: str, resolution: str | None = None, agent: str = "main") -> dict:
    """Đóng mục Cần chú ý đã xử lý xong hoặc hết hiệu lực. alert_id lấy từ report().attention[].id
    ('A12' hoặc 'auto:...'); resolution = đã chốt/làm gì."""
    return _run(core.resolve_alert, alert_id, resolution, agent)


@mcp.tool()
def report(plan_id: str | None = None) -> dict:
    """Báo cáo điều phối: tổng số, %, đang chạy (stale), cần chú ý (mỗi mục what/why/action, id để
    alert_resolve), đợt song song tiếp."""
    return _run(core.report, plan_id)


@mcp.tool()
def today(repo: str | None = None) -> dict:
    """VIỆC HÔM NAY (chỉ đọc): đúng các danh sách trên tab Tổng quan của dashboard, tính từ trạng thái hiện tại. Dùng khi
    user nói "rà soát hôm nay", "hôm nay cần làm gì", "lên list việc hôm nay". repo = một project; bỏ trống = mọi project.
    urgent (quá hạn, đến hạn, đến ngày nhắc/bắt đầu) · suggested (việc của Người đã tới lượt, task nên giao agent) ·
    decisions (cần chốt / bị chặn / lỗi / im lặng: what, why, action, alert_id) · priority_plans · running ·
    projects (đường dẫn repo để đối chiếu git / tài liệu)."""
    return _run(core.today_brief, repo)


@mcp.tool()
def plan_review(plan_id: str | None = None, repo: str | None = None, stale_days: float | None = None,
                limit: int = 60) -> dict:
    """REPLAN: chẩn đoán plan đã chạy lâu (CHỈ ĐỌC, không sửa gì). Dùng khi user nói "replan", "rà soát plan",
    "plan cũ rồi", "dọn plan", hoặc trước khi đặt lại ưu tiên. Phạm vi: plan_id | repo (mọi plan active của
    project) | bỏ trống (mọi plan active). stale_days mặc định theo config review_stale_days (7).
    findings[] (sắp theo impact = số task chưa đóng phải chờ, tính cả liên plan): kind ∈ plan_empty (hết task mở →
    đóng) · stuck (blocked/paused/failed lâu; chain = task kẹt theo) · chain_blocked · overdue · overlap (plan trùng /
    bị plan mới thay) · plan_dormant · context_stale (plan khác đã sửa cùng file sau khi context được viết) ·
    priority_drift · split_candidate · parent_open. Mỗi mục có what / why / suggest.
    Sau đó: đọc lại source/docs + git log để cập nhật bối cảnh, trình bày đề xuất cho user và CHỜ user chốt;
    áp dụng bằng 1 lần task_batch (+ plan_update để đóng plan / sửa context). Không tự áp dụng."""
    return _run(core.plan_review, plan_id, repo, stale_days, limit)


@mcp.tool()
def dashboard_open(open_browser: bool = True) -> dict:
    """Mở dashboard: tự bật nếu chưa chạy, mở trình duyệt, trả về url. Dùng khi user nói "mở dashboard",
    "xem dashboard", "dashboard ở đâu". Luôn đưa url cho user (trình duyệt có thể không mở được trên máy từ xa)."""
    return core.ensure_dashboard(wait=5.0, open_browser=open_browser)


@mcp.tool()
async def upgrade_software() -> dict:
    """NÂNG CẤP PHẦN MỀM agent-tasks lên bản mới nhất trên GitHub (git pull + cài lại MCP/hook/skill + khởi động lại
    dashboard + tự nạp lại tool MCP trong phiên này). Dùng khi user nói: "update version agent-tasks", "update agent-tasks",
    "upgrade agent-tasks", "cập nhật agent-tasks", "nâng cấp agent-tasks", "cài bản mới agent-tasks", "pull agent-tasks mới".
    KHÔNG dùng để cập nhật trạng thái/tiến độ task (đó là task_progress / task_finish).
    Sau khi chạy: reloaded=true → tool mới dùng được ngay; reloaded=false → báo user /mcp → reconnect agent_tasks."""
    import asyncio
    r = await asyncio.to_thread(subprocess.run, [sys.executable, str(core.ROOT / "install.py"), "update"],
                                cwd=core.ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=600)
    out = (r.stdout + ("\n" + r.stderr if r.stderr else "")).strip()
    if r.returncode != 0:
        return {"ok": False, "repo": str(core.ROOT), "output": out[-3000:],
                "next": "Nâng cấp lỗi — xem output (thường do repo có sửa đổi chưa commit hoặc lệch nhánh)."}
    res = {"ok": True, "repo": str(core.ROOT), "output": out[-3000:]}
    try:
        res["tools"] = _hot_reload()
        res["reloaded"] = True
        try:  # báo client tải lại danh sách tool (Claude Code hỗ trợ tools/list_changed)
            await mcp.get_context().session.send_tool_list_changed()
            res["next"] = "Đã nạp bản mới vào MCP server đang chạy — tool mới dùng được ngay trong phiên này."
        except Exception:
            res["next"] = ("Đã nạp code mới nhưng không báo được client — nếu chưa thấy tool mới: "
                           "/mcp → reconnect agent_tasks (hoặc mở phiên mới).")
    except Exception as e:
        res["reloaded"] = False
        res["reload_error"] = f"{type(e).__name__}: {e}"
        res["next"] = "Không tự nạp lại được — /mcp → reconnect agent_tasks (hoặc mở phiên mới) để dùng bản mới."
    return res


def _hot_reload() -> list[str]:
    """Nạp lại core + server.py mới vào tiến trình đang chạy, giữ nguyên kết nối stdio với client:
    chạy server.py mới trong namespace riêng rồi thay bộ tool của server đang chạy bằng bộ tool mới."""
    import importlib
    importlib.reload(core)
    path = Path(__file__).resolve()
    ns = {"__name__": f"{__package__}._reloaded", "__package__": __package__, "__file__": str(path)}
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), ns)
    fresh = ns["mcp"]
    # tool mới gọi mcp.get_context() → phải trỏ về server đang chạy (có phiên của client), giữ nhãn phiên cũ
    ns.update(mcp=mcp, _SID=_SID, _CLIENT=_CLIENT)
    mcp._tool_manager._tools = dict(fresh._tool_manager._tools)
    return sorted(mcp._tool_manager._tools)


def _enable_tools_list_changed() -> None:
    """Khai báo capability tools.listChanged để client chịu nghe thông báo đổi danh sách tool."""
    try:
        from mcp.server.lowlevel.server import NotificationOptions
        low = mcp._mcp_server
        orig = low.create_initialization_options

        def opts(notification_options=None, experimental_capabilities=None):
            return orig(notification_options or NotificationOptions(tools_changed=True), experimental_capabilities)
        low.create_initialization_options = opts
    except Exception:  # bản mcp khác: bỏ qua, upgrade vẫn chạy, chỉ là phải reconnect tay
        pass


def _end_session() -> None:
    """Client đóng stdio → tiến trình thoát: task phiên này còn giữ chuyển paused (như hook session-end của Claude)."""
    if not (_CLIENT and _CLIENT != "claude"):
        return
    con = _con()
    try:
        if con.execute("SELECT 1 FROM sessions WHERE session_id=?", (_SID,)).fetchone():
            core.session_end(con, _SID, "mcp", f"phiên {_CLIENT} kết thúc khi task còn in_progress (MCP server tự chuyển)")
    finally:
        con.close()


def main():
    _enable_tools_list_changed()
    try:
        mcp.run()
    finally:
        try:
            _end_session()
        except Exception:
            pass


if __name__ == "__main__":
    main()
