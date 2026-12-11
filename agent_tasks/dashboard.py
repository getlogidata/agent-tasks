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


def state(plan: str | None, show_done: bool = False) -> dict:
    con = core.connect()
    try:
        plans = core.list_plans(con, include_closed=True)
        # xem tất cả: task của các plan đang mở; task xong/huỷ chỉ gửi khi tick "hiện task xong"
        tasks = core.list_tasks(con, plan) if plan else core.list_tasks(
            con, status=list(core.OPEN) + (list(core.CLOSED) if show_done else []), active_only=True)
        rep = core.report(con, plan)
        nxt = {t["id"] for t in core.ready_tasks(con, plan, limit=50, include_human=True)["parallel_batch"]}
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
                    return self._send(200, core.overview(con, q.get("plan") or None, int(q.get("days") or 14)))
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
                return self._send(200, state(q.get("plan") or None, q.get("done") == "1"))
            m = re.fullmatch(r"/api/plan/(P?\d+)", u.path)
            if m:
                con = core.connect()
                try:
                    return self._send(200, core.get_plan(con, m.group(1)))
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
