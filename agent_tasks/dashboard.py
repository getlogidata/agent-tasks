"""Dashboard agent_tasks — http.server thư viện chuẩn, chỉ nghe 127.0.0.1."""
from __future__ import annotations

import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_tasks import core  # noqa: E402

HTML = (Path(__file__).resolve().parent / "dashboard.html").read_text(encoding="utf-8")


def _project_report(con, plan_ids: set[str]) -> dict:
    """Báo cáo gộp cho một project (= các plan đang mở cùng repo): lọc lại báo cáo toàn bộ theo plan."""
    rep = core.report(con, None)
    leaves = [t for t in core.list_tasks(con, active_only=True) if t["plan_id"] in plan_ids and not t["has_children"]]
    ids = {t["id"] for t in leaves}
    cnt: dict[str, int] = {}
    for t in leaves:
        cnt[t["status"]] = cnt.get(t["status"], 0) + 1
    tid = lambda s: s.split(" ", 1)[0]  # noqa: E731 — "T12 tiêu đề" → "T12"
    return {**rep, "plan": "PROJECT", "total": len(leaves), "counts": cnt,
            "pct_done": round(100 * cnt.get("done", 0) / len(leaves)) if leaves else 0,
            "in_progress": [x for x in rep["in_progress"] if x["id"] in ids],
            "attention": [a for a in rep["attention"] if a.get("plan") in plan_ids or a.get("task") in ids],
            "next_parallel_batch": [x for x in rep["next_parallel_batch"] if tid(x) in ids],
            "human_ready": [x for x in rep["human_ready"] if tid(x) in ids],
            "waiting_on_deps": sum(1 for t in leaves if t["status"] in ("todo", "paused") and t.get("waiting_on"))}


def _linked_outside(con, tasks: list[dict], scope: set[str]) -> list[dict]:
    """Task NGOÀI phạm vi đang xem nhưng nối phụ thuộc (hai chiều) với task trong phạm vi — để view Sơ đồ
    vẽ được phụ thuộc chéo plan. Phụ thuộc vào task cha ngoài phạm vi = kéo theo các task lá của nó."""
    have = {int(t["id"][1:]) for t in tasks}
    if not have:
        return []
    q = ",".join("?" * len(have))
    ids = {r[0] for r in con.execute(f"SELECT depends_on FROM deps WHERE task_id IN ({q})", list(have))}
    ids |= {r[0] for r in con.execute(f"SELECT task_id FROM deps WHERE depends_on IN ({q})", list(have))}
    ids -= have
    todo, out = list(ids), set()
    while todo:  # task cha → mọi task con (lá) của nó
        i = todo.pop()
        if i in out or i in have:
            continue
        out.add(i)
        todo += [r[0] for r in con.execute("SELECT id FROM tasks WHERE parent_id=?", (i,))]
    if not out:
        return []
    rows = con.execute(f"SELECT * FROM tasks WHERE id IN ({','.join('?' * len(out))})", list(out)).fetchall()
    ext = [core.task_dict(con, r) for r in rows]
    for t in ext:  # cùng phạm vi (vd. task đã xong bị lọc khỏi danh sách) thì không tính là "ngoài"
        t["ext"] = t["plan_id"] not in scope
    return ext


def _days(v) -> int:
    """Khoảng xem của tab Tổng quan (số ngày; 0 = toàn bộ). Thiếu / không phải số → 7 ngày."""
    return min(int(v), 3650) if v and v.isdigit() else 7


def state(plan: str | None, show_done: bool = False, project: str | None = None) -> dict:
    con = core.connect()
    try:
        plans = core.list_plans(con, include_closed=True)
        # xem tất cả: task của các plan đang mở; task xong/huỷ chỉ gửi khi tick "hiện task xong"
        tasks = core.list_tasks(con, plan) if plan else core.list_tasks(
            con, status=list(core.OPEN) + (list(core.CLOSED) if show_done else []), active_only=True)
        pids = {plan} if plan else set()
        if plan:
            rep = core.report(con, plan)
        elif project:
            # project = nhóm plan đang mở cùng repo (cột trái gom theo p.repo; plan không repo → "-")
            pids = {p["id"] for p in plans if p["status"] == "active" and (p["repo"] or "-") == project}
            tasks = [t for t in tasks if t["plan_id"] in pids]
            rep = _project_report(con, pids)
        else:
            rep = core.report(con, None)
        # task ngoài phạm vi có phụ thuộc chéo (chỉ view Sơ đồ dùng; cột/Gantt bỏ qua cờ ext)
        if plan or project:
            tasks += _linked_outside(con, tasks, pids)
        nxt = {t["id"] for t in core.ready_tasks(con, None if project else plan, limit=50,
                                                  include_human=True)["parallel_batch"]}
        for p in {t["plan_id"] for t in tasks if t.get("ext") and t["status"] == "todo"}:
            # task ngoài plan: nhãn Sẵn sàng theo plan của chính nó
            nxt |= {x["id"] for x in core.ready_tasks(con, p, limit=50, include_human=True)["parallel_batch"]}
        # mốc thời gian thô (epoch giây) cho view Gantt: c=tạo, s=bắt đầu, f=kết thúc, u=diễn biến cuối
        ids = [int(t["id"][1:]) for t in tasks]
        raw = {r["id"]: r for r in con.execute(
            f"SELECT id,created_at,started_at,finished_at,COALESCE(last_event_at,updated_at) u FROM tasks "
            f"WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
        for t in tasks:
            t["ready"] = t["id"] in nxt
            r = raw.get(int(t["id"][1:]))
            if r:
                t["ts"] = {"c": r["created_at"], "s": r["started_at"], "f": r["finished_at"], "u": r["u"]}
        return {"plans": plans, "tasks": tasks, "report": rep, "now": core.now(),
                "events": core.recent_events(con, 60, plan), "sessions": core.list_sessions(con)}
    finally:
        con.close()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        b = body if isinstance(body, bytes) else (
            body.encode() if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/":
                return self._send(200, HTML, "text/html; charset=utf-8")
            if u.path == "/api/overview":
                con = core.connect()
                try:
                    return self._send(200, core.overview(con, q.get("plan") or None, _days(q.get("days")),
                                                       q.get("project") or None))
                finally:
                    con.close()
            if u.path == "/api/review":  # nút "Rà soát hôm nay": thư mục để mở Claude Code
                con = core.connect()
                try:
                    p = core._repo_path(con, q["project"]) if q.get("project") else None
                    return self._send(200, {"cwd": p or str(core.ROOT)})
                finally:
                    con.close()
            if u.path == "/api/events":
                con = core.connect()
                try:
                    return self._send(200, core.recent_events(con, min(int(q.get("limit") or 200), 2000),
                                                              q.get("plan") or None))
                finally:
                    con.close()
            if u.path == "/api/state":
                return self._send(200, state(q.get("plan") or None, q.get("done") == "1", q.get("project") or None))
            m = re.fullmatch(r"/api/plan/(P?\d+)/review", u.path)
            if m:  # replan: chẩn đoán chỉ đọc
                con = core.connect()
                try:
                    return self._send(200, core.plan_review(con, m.group(1)))
                finally:
                    con.close()
            m = re.fullmatch(r"/api/plan/(P?\d+)", u.path)
            if m:
                con = core.connect()
                try:
                    return self._send(200, core.get_plan(con, m.group(1)))
                finally:
                    con.close()
            if u.path in ("/api/system", "/api/project"):
                con = core.connect()
                try:
                    return self._send(200, core.system_info(con) if u.path == "/api/system"
                                      else core.project_info(con, q.get("name") or ""))
                finally:
                    con.close()
            m = re.fullmatch(r"/api/task/(T?\d+)", u.path)
            if m:
                con = core.connect()
                try:
                    t = core.get_task(con, m.group(1))
                    # cùng cách tính với /api/state để panel và thẻ hiện cùng nhãn Ready/To do
                    if t.get("status") == "todo":
                        nxt = core.ready_tasks(con, t.get("plan_id"), limit=50, include_human=True)["parallel_batch"]
                        t["ready"] = t["id"] in {x["id"] for x in nxt}
                    return self._send(200, t)
                finally:
                    con.close()
            self._send(404, {"error": "not found"})
        except core.TaskError as e:
            self._send(400, {"error": str(e)})

    def do_POST(self):
        # chống CSRF đơn giản: chỉ nhận JSON từ chính trang dashboard
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self._send(415, {"error": "json only"})
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if urlparse(self.path).path == "/api/alert/resolve":
            con = core.connect()
            try:
                return self._send(200, core.resolve_alert(con, body["id"], body.get("resolution"), actor="dashboard"))
            except (core.TaskError, KeyError) as e:
                return self._send(400, {"error": str(e)})
            finally:
                con.close()
        if urlparse(self.path).path == "/api/project":
            con = core.connect()
            try:
                return self._send(200, core.update_project(con, body["name"], body.get("description") or "",
                                                           actor="dashboard"))
            except (core.TaskError, KeyError) as e:
                return self._send(400, {"error": str(e)})
            finally:
                con.close()
        m = re.fullmatch(r"/api/plan/(P?\d+)/due", urlparse(self.path).path)
        if m:
            con = core.connect()
            try:
                return self._send(200, core.update_plan(con, m.group(1), actor="dashboard", due=body.get("due") or ""))
            except (core.TaskError, KeyError) as e:
                return self._send(400, {"error": str(e)})
            finally:
                con.close()
        m = re.fullmatch(r"/api/task/(T?\d+)/(status|note|priority|assignee|due|start)", urlparse(self.path).path)
        if not m:
            return self._send(404, {"error": "not found"})
        con = core.connect()
        try:
            t, act = m.groups()
            if act == "status":
                r = core.set_status(con, t, body["status"], body.get("reason"), actor="dashboard")
            elif act == "note":
                r = core.note(con, t, body["message"], actor="dashboard")
            elif act == "due":
                r = core.update_task(con, t, actor="dashboard", due=body.get("due") or "")
            elif act == "start":
                r = core.update_task(con, t, actor="dashboard", start=body.get("start") or "")
            elif act == "assignee":
                r = core.update_task(con, t, actor="dashboard", assignee=body["assignee"])
            else:
                r = core.update_task(con, t, actor="dashboard", priority=int(body["priority"]))
            self._send(200, r)
        except (core.TaskError, KeyError) as e:
            self._send(400, {"error": str(e)})
        finally:
            con.close()


def main():
    port = int(core.load_config().get("dashboard_port", 8765))
    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    print(f"agent_tasks dashboard: http://127.0.0.1:{port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
