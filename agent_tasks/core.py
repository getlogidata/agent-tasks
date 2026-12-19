"""Lõi agent_tasks: schema SQLite + nghiệp vụ task. Chỉ dùng thư viện chuẩn
(để hook Claude Code chạy bằng python3 hệ thống, không cần venv)."""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
import zlib
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Cấu hình + dữ liệu theo user/máy, tách khỏi code (code đặt đâu cũng được, dùng chung cho nhiều project)
CONFIG_PATH = Path(os.environ.get("AGENT_TASKS_CONFIG") or Path.home() / ".config" / "agent_tasks" / "config.json")
DATA_DIR = Path(os.environ.get("AGENT_TASKS_DATA") or Path.home() / ".local" / "share" / "agent_tasks")
MARKER = ".agent_tasks.json"  # đặt ở gốc repo để bật agent_tasks cho repo đó (commit được cho cả team)
TZ = timezone(timedelta(hours=7))

STATUSES = ("todo", "in_progress", "paused", "blocked", "done", "failed", "cancelled")
OPEN = ("todo", "in_progress", "paused", "blocked", "failed")
CLOSED = ("done", "cancelled")
DUE_SOON_H = 48  # còn ≤ 48 giờ = "sắp đến hạn"
ASSIGNEES = ("agent", "human")  # ai làm task: AI Agent (mặc định) hay Người


def norm_assignee(v) -> str:
    """Nhận 'agent' | 'ai' | 'bot' | 'human' | 'người' | 'nguoi' | 'user' (không phân biệt hoa thường)."""
    s = str(v or "agent").strip().lower()
    if s in ("agent", "ai", "ai agent", "bot", "claude", "codex"):
        return "agent"
    if s in ("human", "người", "nguoi", "user", "person", "manual"):
        return "human"
    raise TaskError(f"assignee phải là 'agent' (AI Agent) hoặc 'human' (Người), nhận {v!r}")


def load_config() -> dict:
    cfg = {"projects": [], "all_git_repos": False, "strict": False, "stale_minutes": 30,
           "dashboard_port": 8765, "db": str(DATA_DIR / "tasks.db")}
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    cfg["projects"] = cfg.get("projects", []) + cfg.pop("repos", [])  # tương thích khoá cũ
    if os.environ.get("AGENT_TASKS_DB"):
        cfg["db"] = os.environ["AGENT_TASKS_DB"]
    return cfg


def dashboard_url(cfg: dict | None = None) -> str:
    return f"http://127.0.0.1:{int((cfg or load_config()).get('dashboard_port', 8765))}"


def _port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


def ensure_dashboard(cfg: dict | None = None, wait: float = 0.0, open_browser: bool = False) -> dict:
    """Bật dashboard nếu chưa chạy (tiến trình tách rời, sống tiếp sau khi tiến trình gọi thoát).
    wait = số giây chờ cổng lên; open_browser = mở trình duyệt khi đã lên."""
    cfg = cfg or load_config()
    port = int(cfg.get("dashboard_port", 8765))
    url = dashboard_url(cfg)
    started = False
    if not _port_open(port):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        log = open(DATA_DIR / "dashboard.log", "a", encoding="utf-8")
        if os.name == "nt":  # Windows: tách hẳn khỏi tiến trình cha, không mở cửa sổ console
            detach = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                      | subprocess.CREATE_NO_WINDOW}
        else:
            detach = {"start_new_session": True}
        subprocess.Popen([sys.executable, "-m", "agent_tasks.dashboard"], cwd=ROOT, stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, **detach)
        started = True
        deadline = time.time() + wait
        while time.time() < deadline and not _port_open(port):
            time.sleep(0.2)
    running = _port_open(port)
    opened = bool(open_browser and running and webbrowser.open(url))
    return {"url": url, "running": running, "started": started, "browser_opened": opened}


def _is_our_dashboard(url: str) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(url + "/", timeout=2) as r:
            head = r.read(4096)
            # tiêu đề cũ "agent_tasks": để vẫn tắt được dashboard bản cũ đang chạy khi update
            return b"<title>Agent Tasks</title>" in head or b"<title>agent_tasks</title>" in head
    except OSError:
        return False


def _listen_pids(port: int) -> set[int]:
    """PID đang nghe cổng (chỉ thư viện chuẩn + lệnh có sẵn của hệ điều hành)."""
    pids: set[int] = set()
    try:
        if os.name == "nt":
            out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True).stdout
            for line in out.splitlines():
                f = line.split()
                if len(f) >= 5 and f[3] == "LISTENING" and f[1].rsplit(":", 1)[-1] == str(port):
                    pids.add(int(f[4]))
        else:
            out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                                 capture_output=True, text=True).stdout
            pids.update(int(x) for x in out.split() if x.isdigit())
    except (OSError, ValueError):
        pass
    return pids


def stop_dashboard(cfg: dict | None = None) -> dict:
    """Tắt dashboard đang chạy (chỉ khi tiến trình trên cổng đúng là dashboard agent_tasks)."""
    cfg = cfg or load_config()
    port = int(cfg.get("dashboard_port", 8765))
    url = dashboard_url(cfg)
    if not _port_open(port):
        return {"url": url, "was_running": False, "stopped": True}
    if not _is_our_dashboard(url):
        return {"url": url, "was_running": True, "stopped": False,
                "error": f"cổng {port} đang bị chương trình khác dùng — không tắt"}
    pids = _listen_pids(port)
    if not pids:
        return {"url": url, "was_running": True, "stopped": False,
                "error": "không tìm được tiến trình đang giữ cổng (cần lệnh lsof trên macOS/Linux)"}
    for pid in pids:
        try:
            os.kill(pid, 15)  # SIGTERM; trên Windows là TerminateProcess
        except OSError:
            pass
    deadline = time.time() + 5
    while time.time() < deadline and _port_open(port):
        time.sleep(0.2)
    return {"url": url, "was_running": True, "stopped": not _port_open(port), "pids": sorted(pids)}


def save_config(cfg: dict):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    keep = {k: v for k, v in cfg.items() if k != "db" or v != str(DATA_DIR / "tasks.db")}
    CONFIG_PATH.write_text(json.dumps(keep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _git_root(start: Path) -> Path | None:
    """Gốc repo chính; worktree (.git là file) quy về repo chính để chung tên project."""
    for d in [start, *start.parents]:
        g = d / ".git"
        if g.is_dir():
            return d
        if g.is_file():
            txt = g.read_text(encoding="utf-8", errors="ignore").strip()
            if txt.startswith("gitdir:"):
                gd = Path(txt.split(":", 1)[1].strip())
                gd = gd if gd.is_absolute() else (d / gd).resolve()
                if gd.parent.name == "worktrees":  # <repo>/.git/worktrees/<tên>
                    return gd.parent.parent.parent
            return d
    return None


def resolve_project(cwd: str | None, cfg: dict | None = None) -> dict | None:
    """Project mà cwd thuộc về, theo thứ tự ưu tiên:
    1. file .agent_tasks.json gần nhất đi ngược lên ({"enabled": false} = tắt);
    2. config.projects (đường dẫn dài nhất khớp);
    3. all_git_repos=true → gốc git repo.
    Trả {name, path, strict} hoặc None (agent_tasks không áp)."""
    cfg = cfg or load_config()
    c = Path(os.path.realpath(cwd or os.getcwd()))
    for d in [c, *c.parents]:
        m = d / MARKER
        if m.is_file():
            try:
                mk = json.loads(m.read_text(encoding="utf-8") or "{}")
            except ValueError:
                mk = {}
            if mk.get("enabled", True) is False:
                return None
            return {"name": mk.get("name") or d.name, "path": str(d), "strict": mk.get("strict", cfg["strict"]),
                    "source": "marker"}
    best = None
    for pr in cfg["projects"]:
        p = Path(os.path.realpath(os.path.expanduser(pr["path"])))
        if (c == p or p in c.parents) and (not best or len(str(p)) > len(best["path"])):
            best = {"name": pr.get("name") or p.name, "path": str(p), "strict": pr.get("strict", cfg["strict"]),
                    "source": "config"}
    if best:
        return best
    if cfg.get("all_git_repos"):
        g = _git_root(c)
        if g:
            return {"name": g.name, "path": str(g), "strict": cfg["strict"], "source": "all_git"}
    return None


SCHEMA = """
CREATE TABLE IF NOT EXISTS plans(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, goal TEXT, source TEXT, repo TEXT,
  status TEXT NOT NULL DEFAULT 'active', created_at REAL, updated_at REAL, context TEXT, docs TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY, plan_id INTEGER REFERENCES plans(id), parent_id INTEGER REFERENCES tasks(id),
  key TEXT, title TEXT NOT NULL, description TEXT, acceptance TEXT, repo TEXT,
  scope TEXT DEFAULT '[]', priority INTEGER DEFAULT 2, status TEXT NOT NULL DEFAULT 'todo',
  progress INTEGER DEFAULT 0, owner TEXT, session_id TEXT, blocked_reason TEXT,
  summary TEXT, outputs TEXT DEFAULT '[]', assignee TEXT DEFAULT 'agent', docs TEXT DEFAULT '[]', due_at REAL, start_at REAL,
  created_at REAL, started_at REAL, updated_at REAL, finished_at REAL, last_event_at REAL);
CREATE TABLE IF NOT EXISTS deps(
  task_id INTEGER NOT NULL REFERENCES tasks(id), depends_on INTEGER NOT NULL REFERENCES tasks(id),
  PRIMARY KEY(task_id, depends_on));
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, task_id INTEGER, plan_id INTEGER, ts REAL, kind TEXT, message TEXT,
  progress INTEGER, actor TEXT, session_id TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS sessions(
  session_id TEXT PRIMARY KEY, cwd TEXT, repo TEXT, started_at REAL, last_seen REAL,
  turn_started_at REAL, edited_at REAL, status TEXT DEFAULT 'active');
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY, task_id INTEGER, plan_id INTEGER, kind TEXT NOT NULL DEFAULT 'custom', akey TEXT,
  what TEXT, why TEXT, action TEXT, actor TEXT, created_at REAL,
  resolved_at REAL, resolved_by TEXT, resolution TEXT);
CREATE TABLE IF NOT EXISTS projects(
  name TEXT PRIMARY KEY, description TEXT, created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS autoruns(
  id INTEGER PRIMARY KEY, session_id TEXT, plan_id INTEGER, repo TEXT, actor TEXT, allow TEXT,
  started_at REAL, last_block_at REAL, ended_at REAL, end_reason TEXT);
CREATE INDEX IF NOT EXISTS ix_alerts_open ON alerts(resolved_at, task_id);
CREATE INDEX IF NOT EXISTS ix_tasks_plan ON tasks(plan_id, status);
CREATE INDEX IF NOT EXISTS ix_events_task ON events(task_id, ts);
"""


class TaskError(Exception):
    pass


def now() -> float:
    return time.time()


def fmt_ts(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M") if ts else None


_DUE_FMTS = ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%d/%m %H:%M", "%d/%m",
             "%d-%m-%Y", "%d.%m.%Y")


def parse_due(v, start=False) -> float | None:
    """Hạn chót → timestamp. Nhận '2026-12-25', '2026-12-25 17:00', ISO, '25/12', '25/12/2026 17:00', số giây.
    Chỉ có ngày → 23:59 ngày đó (giờ VN). Không có năm → năm nay (đã qua > 6 tháng thì sang năm).
    '' / 'none' / 'clear' → None (xoá hạn)."""
    if v is None or (isinstance(v, str) and v.strip().lower() in ("", "none", "null", "clear", "xoá", "xoa")):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    dt = None
    for f in _DUE_FMTS:
        try:
            dt = datetime.strptime(s, f)
        except ValueError:
            continue
        if "%H" not in f:
            dt = dt.replace(hour=0, minute=0) if start else dt.replace(hour=23, minute=59)
        if "%Y" not in f:
            dt = dt.replace(year=datetime.now(TZ).year)
            if dt.replace(tzinfo=TZ).timestamp() < now() - 180 * 86400:
                dt = dt.replace(year=dt.year + 1)
        break
    if dt is None:
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            raise TaskError(f"không đọc được hạn {v!r} — dùng YYYY-MM-DD [HH:MM] hoặc DD/MM[/YYYY] [HH:MM]")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.timestamp()


def fmt_due(ts: float | None) -> str | None:
    if not ts:
        return None
    d = datetime.fromtimestamp(ts, TZ)
    return d.strftime("%Y-%m-%d") if (d.hour, d.minute) == (23, 59) else d.strftime("%Y-%m-%d %H:%M")


def parse_start(v) -> float | None:
    """Ngày bắt đầu dự kiến → timestamp. Cùng định dạng parse_due; chỉ có ngày → 00:00 ngày đó."""
    return parse_due(v, start=True)


def fmt_start(ts: float | None) -> str | None:
    if not ts:
        return None
    d = datetime.fromtimestamp(ts, TZ)
    return d.strftime("%Y-%m-%d") if (d.hour, d.minute) == (0, 0) else d.strftime("%Y-%m-%d %H:%M")


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or load_config()["db"]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=10000")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(tasks)")}
    for col, ddl in (("assignee", "TEXT DEFAULT 'agent'"), ("docs", "TEXT DEFAULT '[]'"), ("due_at", "REAL"),
                     ("start_at", "REAL")):  # nâng cấp DB cũ
        if col not in cols:
            try:
                con.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError:  # phiên khác vừa thêm cùng lúc
                pass
    pcols = {r[1] for r in con.execute("PRAGMA table_info(plans)")}
    for col, ddl in (("context", "TEXT"), ("docs", "TEXT DEFAULT '[]'"), ("due_at", "REAL")):  # nâng cấp DB cũ
        if col not in pcols:
            try:
                con.execute(f"ALTER TABLE plans ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError:
                pass
    if "client" not in {r[1] for r in con.execute("PRAGMA table_info(sessions)")}:
        try:  # claude (hook) | codex | tên client MCP khác (server tự ghi)
            con.execute("ALTER TABLE sessions ADD COLUMN client TEXT")
        except sqlite3.OperationalError:
            pass
    return con


class tx:
    """Giao dịch ghi IMMEDIATE — khoá ghi ngay để claim task là nguyên tử giữa nhiều phiên.
    Lồng được: đã ở trong giao dịch (task_batch atomic) thì dùng SAVEPOINT — lỗi chỉ huỷ phần của lệnh con."""

    _n = 0

    def __init__(self, con):
        self.con = con
        self.sp = None

    def __enter__(self):
        if self.con.in_transaction:
            tx._n += 1
            self.sp = f"sp{tx._n}"
            self.con.execute(f"SAVEPOINT {self.sp}")
        else:
            self.con.execute("BEGIN IMMEDIATE")
        return self.con

    def __exit__(self, et, ev, tb):
        if self.sp:
            if et:
                self.con.execute(f"ROLLBACK TO {self.sp}")
            self.con.execute(f"RELEASE {self.sp}")
        else:
            self.con.execute("ROLLBACK" if et else "COMMIT")


# ───────────────────────── tiện ích ─────────────────────────

def tid(v) -> int:
    """Nhận 12 | '12' | 'T12' | 't-12'."""
    if isinstance(v, int):
        return v
    s = str(v).strip().upper().lstrip("T").lstrip("-")
    if not s.isdigit():
        raise TaskError(f"task id không hợp lệ: {v!r}")
    return int(s)


def pid(v) -> int:
    if isinstance(v, int):
        return v
    s = str(v).strip().upper().lstrip("P").lstrip("-")
    if not s.isdigit():
        raise TaskError(f"plan id không hợp lệ: {v!r}")
    return int(s)


def _task_row(con, task_id: int) -> sqlite3.Row:
    r = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not r:
        raise TaskError(f"không có task T{task_id}")
    return r


def _event(con, task_id, plan_id, kind, message=None, progress=None, actor=None, session_id=None, data=None):
    ts = now()
    con.execute("INSERT INTO events(task_id,plan_id,ts,kind,message,progress,actor,session_id,data) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (task_id, plan_id, ts, kind, message, progress, actor, session_id,
                 json.dumps(data, ensure_ascii=False) if data else None))
    if task_id:
        con.execute("UPDATE tasks SET last_event_at=?, updated_at=? WHERE id=?", (ts, ts, task_id))


def _deps(con, task_id):
    return [r[0] for r in con.execute("SELECT depends_on FROM deps WHERE task_id=?", (task_id,))]


def _would_cycle(con, task_id, dep_id) -> bool:
    """Thêm task_id -> dep_id có tạo vòng không (dep_id có phụ thuộc ngược về task_id?)."""
    stack, seen = [dep_id], set()
    while stack:
        cur = stack.pop()
        if cur == task_id:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(_deps(con, cur))
    return False


def _add_dep(con, task_id, dep_id):
    if task_id == dep_id:
        raise TaskError("task không thể phụ thuộc chính nó")
    _task_row(con, dep_id)
    if _would_cycle(con, task_id, dep_id):
        raise TaskError(f"T{task_id} -> T{dep_id} tạo vòng phụ thuộc")
    con.execute("INSERT OR IGNORE INTO deps VALUES(?,?)", (task_id, dep_id))


def _autoresolve(con, task_id, new_status, actor=None):
    """Mục cần chú ý hết hiệu lực khi task đổi trạng thái: xong/huỷ → đóng hết; rời blocked/failed/paused →
    đóng mục của trạng thái cũ. Mục 'custom' (cần quyết) chỉ tự đóng khi task xong/huỷ."""
    ts = now()
    if new_status in CLOSED:
        q, a = "task_id=?", (task_id,)
    else:
        q, a = "task_id=? AND kind IN ('blocked','failed','paused') AND kind<>?", (task_id, new_status)
    n = con.execute(f"UPDATE alerts SET resolved_at=?, resolved_by=?, resolution=? WHERE resolved_at IS NULL "
                    f"AND {q}", (ts, actor or "auto", f"tự đóng: task chuyển {new_status}", *a)).rowcount
    return n


def _eff_due(con, r) -> tuple[float | None, str | None]:
    """Hạn hiệu lực: task cha = sớm nhất giữa hạn của nó và các task con chưa đóng; task lá không có hạn riêng
    thì theo hạn gần nhất của task cha/tổ tiên. Trả (timestamp, nguồn: None = hạn riêng | 'T<id>')."""
    kids = con.execute("SELECT * FROM tasks WHERE parent_id=?", (r["id"],)).fetchall()
    if kids:
        best, src = r["due_at"], None
        for k in kids:
            if k["status"] in CLOSED:
                continue
            kd = k["due_at"]
            if kd is None and con.execute("SELECT 1 FROM tasks WHERE parent_id=? LIMIT 1", (k["id"],)).fetchone():
                kd = _eff_due(con, k)[0]
            if kd is not None and (best is None or kd < best):
                best, src = kd, f"T{k['id']}"
        return best, src
    if r["due_at"] is not None:
        return r["due_at"], None
    cur = r["parent_id"]
    while cur:
        a = con.execute("SELECT id, due_at, parent_id FROM tasks WHERE id=?", (cur,)).fetchone()
        if not a:
            break
        if a["due_at"] is not None:
            return a["due_at"], f"T{a['id']}"
        cur = a["parent_id"]
    return None, None


def _due_state(ts, status) -> str | None:
    if ts is None or status in CLOSED:
        return None
    left = ts - now()
    return "overdue" if left < 0 else "soon" if left <= DUE_SOON_H * 3600 else "later"


def _children(con, task_id):
    return con.execute("SELECT * FROM tasks WHERE parent_id=?", (task_id,)).fetchall()


def _ancestors(con, task_id):
    out, cur = [], _task_row(con, task_id)["parent_id"]
    while cur:
        r = _task_row(con, cur)
        out.append(r)
        cur = r["parent_id"]
    return out


def _deps_done(con, task_id) -> tuple[bool, list[str]]:
    """Task và mọi tổ tiên: phụ thuộc đã done/cancelled chưa."""
    ids = [task_id] + [a["id"] for a in _ancestors(con, task_id)]
    waiting = []
    for i in ids:
        for d in _deps(con, i):
            st = _task_row(con, d)["status"]
            if st not in CLOSED:
                waiting.append(f"T{d}({st})")
    return (not waiting, waiting)


def _rollup_parent(con, parent_id, actor=None, session_id=None):
    """Cập nhật task cha theo task con: % trung bình, trạng thái tổng hợp."""
    while parent_id:
        p = _task_row(con, parent_id)
        kids = _children(con, parent_id)
        if not kids:
            return
        live = [k for k in kids if k["status"] != "cancelled"] or kids
        prog = round(sum(100 if k["status"] == "done" else (k["progress"] or 0) for k in live) / len(live))
        sts = {k["status"] for k in live}
        if sts <= {"done", "cancelled"}:
            new = "done"
        elif "in_progress" in sts or "done" in sts:
            new = "in_progress"
        elif "failed" in sts:
            new = "failed"
        elif sts == {"blocked"}:
            new = "blocked"
        else:
            new = p["status"] if p["status"] in ("todo", "paused") else "todo"
        if p["status"] == "cancelled":
            new = "cancelled"
        if new != p["status"] or prog != p["progress"]:
            ts = now()
            con.execute("UPDATE tasks SET status=?, progress=?, updated_at=?, "
                        "started_at=COALESCE(started_at, CASE WHEN ?='in_progress' THEN ? END), "
                        "finished_at=CASE WHEN ?='done' THEN ? ELSE NULL END WHERE id=?",
                        (new, prog, ts, new, ts, new, ts, parent_id))
            if new != p["status"]:
                _event(con, parent_id, p["plan_id"], "rollup", f"tổng hợp từ task con: {p['status']} → {new}",
                       prog, actor, session_id)
        parent_id = p["parent_id"]


def task_dict(con, r: sqlite3.Row, detail=False) -> dict:
    d = {k: r[k] for k in ("id", "plan_id", "parent_id", "key", "title", "status", "progress",
                           "priority", "owner", "repo", "blocked_reason")}
    d["id"] = f"T{r['id']}"
    d["parent_id"] = f"T{r['parent_id']}" if r["parent_id"] else None
    d["plan_id"] = f"P{r['plan_id']}" if r["plan_id"] else None
    d["depends_on"] = [f"T{x}" for x in _deps(con, r["id"])]
    d["scope"] = json.loads(r["scope"] or "[]")
    d["assignee"] = r["assignee"] or "agent"
    d["docs"] = json.loads(r["docs"] or "[]")
    due, src = _eff_due(con, r)
    d["due"] = fmt_due(due)
    d["due_from"] = src  # None = hạn riêng của task; 'T<id>' = lấy từ task cha / task con
    d["due_own"] = fmt_due(r["due_at"])
    d["start"] = fmt_start(r["start_at"])  # bắt đầu dự kiến (kế hoạch); khác started = lúc bắt đầu thật
    d["due_state"] = _due_state(due, r["status"])
    d["due_in_h"] = round((due - now()) / 3600, 1) if due is not None else None
    d["has_children"] = bool(con.execute("SELECT 1 FROM tasks WHERE parent_id=? LIMIT 1", (r["id"],)).fetchone())
    d["updated"] = fmt_ts(r["last_event_at"] or r["updated_at"])
    if r["status"] in ("todo", "paused"):
        ok, waiting = _deps_done(con, r["id"])
        d["waiting_on"] = waiting
    stale = load_config()["stale_minutes"] * 60
    d["stale"] = _silent_stale(r, stale, now())
    if detail:
        d.update(description=r["description"], acceptance=r["acceptance"], summary=r["summary"],
                 outputs=json.loads(r["outputs"] or "[]"), session_id=r["session_id"],
                 created=fmt_ts(r["created_at"]), started=fmt_ts(r["started_at"]),
                 finished=fmt_ts(r["finished_at"]))
        p = con.execute("SELECT source FROM plans WHERE id=?", (r["plan_id"],)).fetchone() if r["plan_id"] else None
        d["plan_source"] = p["source"] if p else None
        d["repo_path"] = _repo_path(con, r["repo"])
        d["dependents"] = [f"T{x[0]}" for x in con.execute("SELECT task_id FROM deps WHERE depends_on=?", (r["id"],))]
        d["children"] = [task_dict(con, c) for c in _children(con, r["id"])]
        d["events"] = [dict(ts=fmt_ts(e["ts"]), kind=e["kind"], message=e["message"], progress=e["progress"],
                            actor=e["actor"])
                       for e in con.execute("SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT 30",
                                            (r["id"],))]
    return d


def _repo_path(con, repo) -> str | None:
    """Đường dẫn gốc project (để mở tài liệu dạng đường dẫn tương đối): config trước, rồi cwd phiên gần nhất."""
    if not repo:
        return None
    cfg = load_config()
    for pr in cfg["projects"]:
        p = Path(os.path.expanduser(pr["path"]))
        if (pr.get("name") or p.name) == repo:
            return str(p)
    for s in con.execute("SELECT cwd FROM sessions WHERE repo=? AND cwd IS NOT NULL ORDER BY last_seen DESC LIMIT 3",
                         (repo,)):
        pr = resolve_project(s["cwd"], cfg)
        if pr and pr["name"] == repo:
            return pr["path"]
    return None


# ───────────────────────── project ─────────────────────────
# Tên project = chuỗi ghi vào cột repo của plan/task/phiên lúc tạo. Nguồn tên khi tạo plan:
# .agent_tasks.json (name) → config.projects[].name → tên thư mục gốc git. Đổi tên phải sửa cả DB lẫn nguồn đó.

def _short_path(p: Path) -> str:
    return str(p).replace(str(Path.home()), "~", 1)


def _write_marker_name(path: Path, name: str) -> bool:
    """Sửa name trong .agent_tasks.json ở đúng thư mục path (nếu có). Trả True nếu đã sửa."""
    m = path / MARKER
    if not m.is_file():
        return False
    try:
        mk = json.loads(m.read_text(encoding="utf-8") or "{}")
    except ValueError:
        mk = {}
    mk["name"] = name
    m.write_text(json.dumps(mk, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def list_projects(con) -> list[dict]:
    """Mọi project đã biết: khai báo trong config + tên đang có trong DB (plan/task)."""
    cfg = load_config()
    out: dict[str, dict] = {}
    for pr in cfg["projects"]:
        p = Path(os.path.expanduser(pr["path"]))
        name = pr.get("name") or p.name
        out[name] = {"name": name, "path": _short_path(p), "source": "config", "strict": pr.get("strict", cfg["strict"])}
    for r in con.execute(
            "SELECT repo, COUNT(*) n, SUM(status='active') open FROM plans WHERE repo IS NOT NULL GROUP BY repo"):
        d = out.setdefault(r["repo"], {"name": r["repo"], "path": None, "source": "db"})
        d["plans"], d["open_plans"] = r["n"], r["open"] or 0
    for r in con.execute("SELECT name, description FROM projects"):
        out.setdefault(r["name"], {"name": r["name"], "path": None, "source": "db"})["description"] = r["description"]
    for name, d in out.items():
        d.setdefault("plans", 0)
        d.setdefault("open_plans", 0)
        d["open_tasks"] = con.execute(
            f"SELECT COUNT(*) FROM tasks WHERE repo=? AND status IN ({','.join('?' * len(OPEN))})",
            (name, *OPEN)).fetchone()[0]
        if not d["path"]:
            rp = _repo_path(con, name)
            d["path"] = _short_path(Path(rp)) if rp else None
    return sorted(out.values(), key=lambda x: x["name"].lower())


def add_project(con, name: str, path: str | None = None, marker: bool = False, strict: bool | None = None,
                extra: bool = False) -> dict:
    """Tạo (khai báo) project: gắn tên cho thư mục path. marker=True → ghi .agent_tasks.json trong thư mục
    (commit được cho cả team); mặc định ghi vào config của máy này. Cùng path đã khai báo → thay tên/strict."""
    name = (name or "").strip()
    if not name:
        raise TaskError("thiếu tên project")
    p = Path(os.path.realpath(os.path.expanduser(path or os.getcwd())))
    if not p.is_dir():
        raise TaskError(f"không có thư mục {p}")
    cfg = load_config()
    for pr in cfg["projects"] if not extra else []:  # extra = thêm đường dẫn thứ 2+ cho project đã có
        q = Path(os.path.realpath(os.path.expanduser(pr["path"])))
        if q != p and (pr.get("name") or q.name) == name:
            raise TaskError(f"tên '{name}' đã dùng cho {_short_path(q)} — chọn tên khác, project_rename, "
                            f"hoặc project_path_add nếu muốn thêm đường dẫn cho project này")
    if marker:
        m = p / MARKER
        mk = {}
        if m.is_file():
            try:
                mk = json.loads(m.read_text(encoding="utf-8") or "{}")
            except ValueError:
                mk = {}
        mk["name"] = name
        if strict is not None:
            mk["strict"] = strict
        m.write_text(json.dumps(mk, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        where = str(m)
    else:
        old = next((x for x in cfg["projects"]
                    if Path(os.path.realpath(os.path.expanduser(x["path"]))) == p), None)
        cfg["projects"] = [x for x in cfg["projects"] if x is not old]
        entry = {"name": name, "path": _short_path(p)}
        if strict is not None:
            entry["strict"] = strict
        elif old and "strict" in old:
            entry["strict"] = old["strict"]
        cfg["projects"].append(entry)
        save_config(cfg)
        where = str(CONFIG_PATH)
    eff = resolve_project(str(p))
    res = {"ok": True, "name": name, "path": _short_path(p), "saved_to": where,
           "effective_name": eff["name"] if eff else None}
    if eff and eff["name"] != name:
        res["warning"] = (f"thư mục này đang nhận tên '{eff['name']}' từ {MARKER} (ưu tiên hơn config) — "
                          f"dùng marker=true hoặc project_rename để đổi")
    elif eff and eff["path"] != str(p):
        res["warning"] = f"thư mục con của project '{eff['name']}' ({eff['path']})"
    return res


def rename_project(con, old: str, new: str, merge: bool = False, actor: str | None = None,
                   path: str | None = None) -> dict:
    """Đổi tên project: sửa repo của mọi plan/task/phiên trong DB + tên trong config / .agent_tasks.json để
    plan tạo sau cũng mang tên mới. new đã có plan → lỗi, trừ khi merge=True (gộp vào project đó)."""
    old, new = (old or "").strip(), (new or "").strip()
    if not old or not new:
        raise TaskError("thiếu tên cũ hoặc tên mới")
    if old == new:
        raise TaskError("tên mới trùng tên cũ")
    cfg = load_config()
    in_db = con.execute("SELECT 1 FROM plans WHERE repo=? UNION SELECT 1 FROM tasks WHERE repo=? "
                        "UNION SELECT 1 FROM projects WHERE name=? LIMIT 1", (old, old, old)).fetchone()
    entries = [x for x in cfg["projects"]
               if (x.get("name") or Path(os.path.expanduser(x["path"])).name) == old]
    if path:  # thư mục chỉ định: phải đang mang tên old
        pr = resolve_project(os.path.expanduser(path), cfg)
        if not pr or pr["name"] != old:
            raise TaskError(f"thư mục {path} không thuộc project '{old}' (đang là {pr['name'] if pr else 'không có'})")
        path = pr["path"]
    else:
        path = _repo_path(con, old)
    if not (in_db or entries or path):
        raise TaskError(f"không có project '{old}' (xem project_list; project chưa có plan thì truyền path)")
    clash = con.execute("SELECT 1 FROM plans WHERE repo=? LIMIT 1", (new,)).fetchone() or any(
        (x.get("name") or Path(os.path.expanduser(x["path"])).name) == new for x in cfg["projects"])
    if clash and not merge:
        raise TaskError(f"đã có project '{new}' — truyền merge=true nếu muốn gộp '{old}' vào đó")
    changed = []
    with tx(con):
        plan_ids = [r[0] for r in con.execute("SELECT id FROM plans WHERE repo=?", (old,))]
        n_plans = con.execute("UPDATE plans SET repo=?, updated_at=? WHERE repo=?", (new, now(), old)).rowcount
        n_tasks = con.execute("UPDATE tasks SET repo=? WHERE repo=?", (new, old)).rowcount
        con.execute("UPDATE sessions SET repo=? WHERE repo=?", (new, old))
        orow = con.execute("SELECT description, created_at FROM projects WHERE name=?", (old,)).fetchone()
        if orow:  # gộp: giữ mô tả của project đích nếu đã có
            con.execute("INSERT INTO projects(name, description, created_at, updated_at) VALUES(?,?,?,?) "
                        "ON CONFLICT(name) DO UPDATE SET description=COALESCE(NULLIF(projects.description,''), "
                        "excluded.description), updated_at=excluded.updated_at", (new, orow[0], orow[1], now()))
            con.execute("DELETE FROM projects WHERE name=?", (old,))
        for p in plan_ids:
            _event(con, None, p, "project_renamed", f"{old} → {new}", actor=actor)
    for x in entries:
        x["name"] = new
    if entries:
        save_config(cfg)
        changed.append(str(CONFIG_PATH))
    if path and _write_marker_name(Path(path), new):
        changed.append(str(Path(path) / MARKER) + " (nhớ commit)")
    elif path and not entries:
        # tên đang lấy theo thư mục gốc git → khai báo vào config để giữ tên mới
        cfg["projects"].append({"name": new, "path": _short_path(Path(path))})
        save_config(cfg)
        changed.append(str(CONFIG_PATH) + " (khai báo mới)")
    return {"ok": True, "old": old, "new": new, "merged": bool(clash), "plans": n_plans, "tasks": n_tasks,
            "path": _short_path(Path(path)) if path else None, "updated": changed,
            **({} if path else {"warning": "không tìm thấy thư mục của project — plan mới tạo từ thư mục đó có thể "
                                           "vẫn mang tên cũ; dùng project_add(name, path) để gắn"})}


# ───────────────────────── hệ thống + cấu hình project ─────────────────────────
# Hook + MCP cài MỨC USER (áp mọi thư mục); project chỉ là ánh xạ đường dẫn → tên. Một đường dẫn "đang áp dụng"
# khi: hook/MCP toàn cục đã cài + đường dẫn resolve ra đúng tên project + repo không tự tắt hook/MCP ở cấp project.

HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "SubagentStop", "SessionEnd")
HOOK_MARK = "agent_tasks/hooks.py"
SKILL_COPY_MARK = ".installed-by-agent-tasks"
CLAUDE_DIR = Path.home() / ".claude"
CLAUDE_JSON = Path.home() / ".claude.json"
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
_NOWIN = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
_RANK = {"off": 0, "ok": 1, "warn": 2, "err": 3}


def _worst(*st: str) -> str:
    return max(st or ("ok",), key=lambda x: _RANK.get(x, 0)) if any(x != "off" for x in st) else "off"


def _read_json(p: Path) -> dict | None:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _skill_state(dst: Path) -> str:
    """symlink | copy (bản chép của install.py) | other (thư mục của người khác) | missing"""
    if dst.is_symlink():
        return "symlink"
    if (dst / SKILL_COPY_MARK).exists():
        return "copy"
    return "other" if dst.exists() else "missing"


def _git(*a) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True, timeout=5, **_NOWIN)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


FETCH_EVERY = 6 * 3600   # FETCH_HEAD cũ hơn mức này thì fetch lại để biết GitHub có bản mới
FETCH_RETRY = 30 * 60    # fetch lỗi (mất mạng…) thì chờ chừng này mới thử lại
_fetch_lock = threading.Lock()
_fetch_tried = 0.0


def _auto_fetch() -> bool:
    """Chạy nền `git fetch --tags` khi lần fetch cuối đã cũ, để mục Phiên bản tự thấy bản mới trên GitHub.
    Không chặn caller; không hỏi mật khẩu; lỗi thì im lặng. Trả True nếu vừa khởi động một lần fetch."""
    global _fetch_tried
    if os.environ.get("AGENT_TASKS_NO_FETCH") or not (ROOT / ".git").exists():
        return False
    fh, now = ROOT / ".git" / "FETCH_HEAD", time.time()
    if fh.exists() and now - fh.stat().st_mtime < FETCH_EVERY:
        return False
    if now - _fetch_tried < FETCH_RETRY or not _fetch_lock.acquire(blocking=False):
        return False
    _fetch_tried = now

    def run():
        try:
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
            subprocess.run(["git", "-C", str(ROOT), "fetch", "--quiet", "--tags"], capture_output=True,
                           timeout=60, env=env, stdin=subprocess.DEVNULL, **_NOWIN)
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            _fetch_lock.release()

    threading.Thread(target=run, name="agent-tasks-fetch", daemon=True).start()
    return True


def claude_status(cj: dict | None = None) -> dict:
    """Cài đặt cho Claude Code: 6 hook trong ~/.claude/settings.json, MCP mức user (~/.claude.json), skill, quyền."""
    settings = CLAUDE_DIR / "settings.json"
    s = _read_json(settings) or {}
    hook_py = (ROOT / "agent_tasks" / "hooks.py").as_posix()
    hooks = {}
    for ev in HOOK_EVENTS:
        cmd = next((h.get("command") for g in (s.get("hooks") or {}).get(ev, []) for h in g.get("hooks", [])
                    if HOOK_MARK in (h.get("command") or "")), None)
        hooks[ev] = {"installed": bool(cmd), "path_ok": bool(cmd and hook_py in cmd), "command": cmd}
    cmd0 = next((h["command"] for h in hooks.values() if h["command"]), None)
    py = cmd0[1:].split('"', 1)[0] if cmd0 and cmd0.startswith('"') else (cmd0.split()[0] if cmd0 else None)
    cj = cj if cj is not None else (_read_json(CLAUDE_JSON) or {})
    m = (cj.get("mcpServers") or {}).get("agent_tasks")
    mcp = None
    if m:
        args = [str(x) for x in m.get("args") or []]
        mcp = {"command": m.get("command"), "args": args,
               "path_ok": any(Path(a).resolve() == ROOT for a in args if a and not a.startswith("-") and ("/" in a or "\\" in a))}
    skill = _skill_state(CLAUDE_DIR / "skills" / "agent-tasks")
    perm = "mcp__agent_tasks" in ((s.get("permissions") or {}).get("allow") or [])
    n_hooks = sum(h["installed"] for h in hooks.values())
    issues = []
    if not n_hooks:
        issues.append("chưa cài hook")
    elif n_hooks < len(HOOK_EVENTS):
        issues.append(f"thiếu {len(HOOK_EVENTS) - n_hooks}/{len(HOOK_EVENTS)} hook")
    if n_hooks and not all(h["path_ok"] for h in hooks.values() if h["installed"]):
        issues.append("hook trỏ tới thư mục code khác (đã dời repo?)")
    if py and not Path(py).exists():
        issues.append(f"không có Python của hook: {py}")
    if not mcp:
        issues.append("chưa đăng ký MCP agent_tasks")
    elif not mcp["path_ok"]:
        issues.append("MCP trỏ tới thư mục code khác (đã dời repo?)")
    if skill == "missing":
        issues.append("chưa có skill agent-tasks")
    installed = bool(n_hooks or mcp)
    status = "off" if not installed else "err" if any(not i.startswith("chưa có skill") for i in issues) else (
        "warn" if issues else "ok")
    return {"installed": installed, "status": status, "issues": issues, "cli": shutil.which("claude"),
            "settings": _short_path(settings), "hooks": hooks, "hooks_installed": n_hooks, "hook_python": py,
            "mcp": mcp, "skill": skill, "permission": perm,
            "ok": bool(n_hooks == len(HOOK_EVENTS) and mcp and not any("khác" in i or "Python" in i for i in issues))}


def codex_status() -> dict:
    cfgp = CODEX_HOME / "config.toml"
    try:
        txt = cfgp.read_text(encoding="utf-8")
    except OSError:
        txt = ""
    mcp = bool(re.search(r"^\s*\[mcp_servers\.[\"']?agent_tasks[\"']?\]", txt, re.M))
    skill = _skill_state(CODEX_HOME / "skills" / "agent-tasks")
    installed = mcp or skill in ("symlink", "copy")
    issues = ([] if mcp else ["chưa đăng ký MCP agent_tasks"]) + ([] if skill != "missing" else ["chưa có skill"])
    return {"installed": installed, "status": "off" if not installed else ("warn" if issues else "ok"),
            "issues": issues if installed else [], "cli": shutil.which("codex"), "config": _short_path(cfgp),
            "mcp": mcp, "skill": skill, "hooks": False, "ok": installed and mcp}


def system_info(con) -> dict:
    """Toàn cảnh agent_tasks trên máy này: phiên bản, MCP/hook/skill (Claude, Codex), DB, config, dashboard."""
    cfg = load_config()
    try:
        ver = re.search(r'^version\s*=\s*"([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M)
        ver = ver.group(1) if ver else None
    except OSError:
        ver = None
    head, branch = _git("rev-parse", "--short", "HEAD"), _git("rev-parse", "--abbrev-ref", "HEAD")
    dirty = _git("status", "--porcelain", "--untracked-files=no")
    ab = (_git("rev-list", "--left-right", "--count", "HEAD...@{u}") or "").split()
    fh = ROOT / ".git" / "FETCH_HEAD"
    behind = int(ab[1]) if len(ab) == 2 else None
    latest = _git("describe", "--tags", "--abbrev=0", "@{u}") if behind else None
    version = {"version": ver, "commit": head, "branch": branch, "dirty": bool(dirty),
               "dirty_files": len(dirty.splitlines()) if dirty else 0, "ahead": int(ab[0]) if len(ab) == 2 else None,
               "behind": behind, "latest": latest.lstrip("v") if latest and latest.lstrip("v") != ver else None,
               "fetching": _auto_fetch() or _fetch_lock.locked(),
               "last_fetch": fmt_ts(fh.stat().st_mtime) if fh.exists() else None,
               "code_dir": _short_path(ROOT), "python": sys.version.split()[0]}
    version["status"] = "warn" if (behind or dirty) else "ok"
    dbp = Path(cfg["db"])
    files = {suf or "db": (Path(str(dbp) + suf).stat().st_size if Path(str(dbp) + suf).exists() else 0)
             for suf in ("", "-wal", "-shm")}
    tables = ("plans", "tasks", "deps", "events", "sessions", "alerts", "projects")
    counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
    counts["plans_active"] = con.execute("SELECT COUNT(*) FROM plans WHERE status='active'").fetchone()[0]
    counts["tasks_open"] = con.execute(
        f"SELECT COUNT(*) FROM tasks WHERE status IN ({','.join('?' * len(OPEN))})", OPEN).fetchone()[0]
    counts["alerts_open"] = con.execute("SELECT COUNT(*) FROM alerts WHERE resolved_at IS NULL").fetchone()[0]
    first = con.execute("SELECT MIN(created_at) FROM plans").fetchone()[0]
    db = {"path": _short_path(dbp), "size": sum(files.values()), "files": files, "counts": counts,
          "journal": con.execute("PRAGMA journal_mode").fetchone()[0], "sqlite": sqlite3.sqlite_version,
          "since": fmt_ts(first), "env": bool(os.environ.get("AGENT_TASKS_DB") or os.environ.get("AGENT_TASKS_DATA")),
          "status": "warn" if files["db"] > 500 * 2**20 else "ok"}
    raw = _read_json(CONFIG_PATH)
    config = {"path": _short_path(CONFIG_PATH), "exists": raw is not None,
              "env": bool(os.environ.get("AGENT_TASKS_CONFIG")), "all_git_repos": cfg.get("all_git_repos"),
              "strict": cfg.get("strict"), "stale_minutes": cfg.get("stale_minutes"),
              "dashboard_port": cfg.get("dashboard_port"), "projects": len(cfg["projects"]),
              "data_dir": _short_path(DATA_DIR), "raw": raw, "status": "ok" if raw is not None else "warn"}
    cj = _read_json(CLAUDE_JSON) or {}
    claude, codex = claude_status(cj), codex_status()
    since = now() - 86400
    clients = [dict(client=r["client"] or "claude", n=r["n"], active=r["a"] or 0, last=fmt_ts(r["l"]))
               for r in con.execute("SELECT client, COUNT(*) n, SUM(status='active') a, MAX(last_seen) l FROM sessions "
                                    "WHERE last_seen>? GROUP BY client ORDER BY l DESC", (since,))]
    port = int(cfg.get("dashboard_port", 8765))
    dash = {"url": dashboard_url(cfg), "port": port, "pid": os.getpid(), "log": _short_path(DATA_DIR / "dashboard.log")}
    projects = [{"name": p["name"], "path": p["path"], "source": p["source"], "open_plans": p["open_plans"],
                 "open_tasks": p["open_tasks"], "description": p.get("description")} for p in list_projects(con)]
    # chưa cài cho client nào = lỗi; chỉ Codex = Claude "off" không tính là lỗi
    any_client = claude["installed"] or codex["installed"]
    status = _worst(version["status"], db["status"], config["status"], claude["status"], codex["status"],
                    *(() if any_client else ("err",)))
    return {"status": status, "version": version, "claude": claude, "codex": codex, "db": db, "config": config,
            "sessions_24h": clients, "dashboard": dash, "projects": projects, "now": fmt_ts(now())}


def _overrides(p: Path, cj: dict) -> list[dict]:
    """Repo tự tắt agent_tasks ở cấp project — chỉ báo, không tự sửa (có thể là chủ ý; settings.json hay được commit)."""
    out = []
    root = _git_root(p) or p
    for d in dict.fromkeys([p, root]):
        for f in ("settings.json", "settings.local.json"):
            s = _read_json(d / ".claude" / f)
            if s and s.get("disableAllHooks") is True:
                out.append({"kind": "hooks_disabled", "file": _short_path(d / ".claude" / f),
                            "fix": f'bỏ "disableAllHooks": true trong {_short_path(d / ".claude" / f)}'})
    for k, v in (cj.get("projects") or {}).items():
        try:
            kp = Path(os.path.realpath(k))
        except (OSError, ValueError):
            continue
        if kp in (p, root) and "agent_tasks" in ((v or {}).get("disabledMcpServers") or []):
            out.append({"kind": "mcp_disabled", "file": "~/.claude.json", "key": k,
                        "fix": "mở Claude Code trong thư mục này → /mcp → agent_tasks → Enable"})
    return out


def _project_paths(con, name: str, cfg: dict, cj: dict, global_ok: bool) -> list[dict]:
    """Đường dẫn của project: khai báo trong config + thư mục phiên đã dùng tên này (có thể có .agent_tasks.json
    hoặc chưa khai báo). Mỗi đường dẫn kèm trạng thái áp dụng."""
    seen: dict[str, dict] = {}
    for pr in cfg["projects"]:
        p = Path(os.path.realpath(os.path.expanduser(pr["path"])))
        if (pr.get("name") or p.name) == name:
            seen.setdefault(str(p), {"declared": "config"})
    for s in con.execute("SELECT cwd FROM sessions WHERE repo=? AND cwd IS NOT NULL GROUP BY cwd "
                         "ORDER BY MAX(last_seen) DESC LIMIT 50", (name,)):
        c = Path(os.path.realpath(s["cwd"]))
        if not c.is_dir():
            continue
        pr = resolve_project(str(c), cfg)
        if pr and pr["name"] == name:
            seen.setdefault(pr["path"], {"declared": pr["source"]})
        elif not any(c == Path(k) or Path(k) in c.parents for k in seen):
            seen.setdefault(str(_git_root(c) or c), {"declared": None})
    out = []
    for k, meta in seen.items():
        p = Path(k)
        exists = p.is_dir()
        r = resolve_project(k, cfg) if exists else None
        ov = _overrides(p, cj) if exists else []
        state = ("missing" if not exists else "undeclared" if not r else "claimed" if r["name"] != name
                 else "disabled" if ov else "global_missing" if not global_ok else "ok")
        out.append({"path": _short_path(p), "abs": str(p), "exists": exists, "git": bool(exists and _git_root(p)),
                    "declared": meta["declared"] if meta["declared"] != "all_git" or r else None,
                    "marker": exists and (p / MARKER).is_file(), "resolved": r["name"] if r else None,
                    "resolved_path": _short_path(Path(r["path"])) if r else None,
                    "strict": r["strict"] if r else None, "overrides": ov, "state": state})
    order = {"ok": 0, "global_missing": 1, "disabled": 2, "claimed": 3, "undeclared": 4, "missing": 5}
    return sorted(out, key=lambda x: (order[x["state"]], x["path"].lower()))


def project_info(con, name: str) -> dict:
    """Chi tiết project: mô tả, đường dẫn + trạng thái áp dụng hook/MCP, plan/task, phiên gần nhất."""
    name = (name or "").strip()
    cfg = load_config()
    row = con.execute("SELECT * FROM projects WHERE name=?", (name,)).fetchone()
    plans = [p for p in list_plans(con, include_closed=True) if (p["repo"] or "-") == name]
    in_cfg = any((pr.get("name") or Path(os.path.expanduser(pr["path"])).name) == name for pr in cfg["projects"])
    in_db = con.execute("SELECT 1 FROM tasks WHERE repo=? UNION SELECT 1 FROM sessions WHERE repo=? LIMIT 1",
                        (name, name)).fetchone()
    if not (row or plans or in_cfg or in_db):
        raise TaskError(f"không có project '{name}' (xem project_list)")
    cj = _read_json(CLAUDE_JSON) or {}
    claude, codex = claude_status(cj), codex_status()
    paths = _project_paths(con, name, cfg, cj, claude["ok"] or (not claude["installed"] and codex["ok"]))
    active = [p for p in plans if p["status"] == "active"]
    counts: dict[str, int] = {}
    for p in active:
        for k, n in p["counts"].items():
            counts[k] = counts.get(k, 0) + n
    total = sum(counts.values())
    pids = [int(p["id"][1:]) for p in plans]
    q = ",".join("?" * len(pids))
    last = con.execute(f"SELECT MAX(ts) FROM events WHERE plan_id IN ({q})", pids).fetchone()[0] if pids else None
    first = con.execute(f"SELECT MIN(created_at) FROM plans WHERE id IN ({q})", pids).fetchone()[0] if pids else None
    owners = [r[0] for r in con.execute("SELECT owner, MAX(updated_at) u FROM tasks WHERE repo=? AND owner IS NOT NULL "
                                        "GROUP BY owner ORDER BY u DESC LIMIT 8", (name,))]
    sess = [dict(id=r["session_id"], client=r["client"] or "claude", cwd=_short_path(Path(r["cwd"])) if r["cwd"] else None,
                 last=fmt_ts(r["last_seen"]), status=r["status"])
            for r in con.execute("SELECT * FROM sessions WHERE repo=? ORDER BY last_seen DESC LIMIT 5", (name,))]
    open_tasks = con.execute(f"SELECT COUNT(*) FROM tasks WHERE repo=? AND status IN ({','.join('?' * len(OPEN))})",
                             (name, *OPEN)).fetchone()[0]
    ok_paths = [p for p in paths if p["state"] == "ok"]
    status = ("warn" if not paths else "err" if not ok_paths else
              "ok" if all(p["state"] in ("ok", "undeclared", "missing") for p in paths) else "warn")
    return {"name": name, "description": row["description"] if row else None,
            "created": fmt_ts(row["created_at"]) if row and row["created_at"] else fmt_ts(first),
            "updated": fmt_ts(row["updated_at"]) if row else None, "status": status,
            "plans": len(plans), "open_plans": len(active), "counts": counts, "total": total,
            "pct_done": round(100 * counts.get("done", 0) / total) if total else 0, "open_tasks": open_tasks,
            "overdue": sum(p["overdue"] for p in active), "due_soon": sum(p["due_soon"] for p in active),
            "plan_list": [{k: p[k] for k in ("id", "title", "status", "pct_done", "total")} for p in plans[:30]],
            "paths": paths, "owners": owners, "sessions": sess, "last_event": fmt_ts(last),
            "clients": {"claude": {k: claude[k] for k in ("installed", "status", "issues", "ok")},
                        "codex": {k: codex[k] for k in ("installed", "status", "issues", "ok")}},
            "all_git_repos": cfg.get("all_git_repos")}


def update_project(con, name: str, description: str | None = None, actor: str | None = None) -> dict:
    """Sửa thông tin project (mô tả). "" = xoá mô tả."""
    name = (name or "").strip()
    if not name:
        raise TaskError("thiếu tên project")
    project_info(con, name)  # lỗi nếu chưa có project này
    if description is not None:
        with tx(con):
            con.execute("INSERT INTO projects(name, description, created_at, updated_at) VALUES(?,?,?,?) "
                        "ON CONFLICT(name) DO UPDATE SET description=excluded.description, updated_at=excluded.updated_at",
                        (name, description.strip() or None, now(), now()))
    return project_info(con, name)


def project_path_add(con, name: str, path: str, marker: bool = False, strict: bool | None = None) -> dict:
    """Thêm một đường dẫn cho project (project có thể có nhiều đường dẫn: worktree ngoài repo, monorepo, repo tách)."""
    r = add_project(con, name, path, marker, strict, extra=True)
    return {**r, "paths": project_info(con, name)["paths"]}


def project_path_remove(con, name: str, path: str) -> dict:
    """Bỏ một đường dẫn khỏi config. File .agent_tasks.json trong repo (đã commit) thì chỉ báo để xoá tay."""
    p = Path(os.path.realpath(os.path.expanduser(path)))
    cfg = load_config()
    keep = [x for x in cfg["projects"] if not (Path(os.path.realpath(os.path.expanduser(x["path"]))) == p
                                               and (x.get("name") or p.name) == name)]
    removed = len(cfg["projects"]) - len(keep)
    if removed:
        cfg["projects"] = keep
        save_config(cfg)
    res = {"ok": True, "name": name, "path": _short_path(p), "removed_from_config": removed}
    mk = _read_json(p / MARKER)
    if mk is not None and (mk.get("name") or p.name) == name:
        res["warning"] = f"{_short_path(p / MARKER)} vẫn gắn tên '{name}' — xoá file đó (và commit) nếu muốn bỏ hẳn"
    elif not removed:
        raise TaskError(f"đường dẫn {_short_path(p)} không khai báo cho project '{name}' trong config")
    res["paths"] = project_info(con, name)["paths"] if removed or mk else []
    return res


def project_install(con, name: str, paths: list[str] | None = None, codex: bool = False, dry_run: bool = False,
                    marker: bool = False) -> dict:
    """Kiểm + sửa để project chạy được: khai báo các đường dẫn chưa thuộc project, cài lại hook/MCP/skill khi thiếu
    (chạy install.py — có backup ~/.claude/settings.json). Override cấp project (repo tự tắt hook/MCP) chỉ báo."""
    cfg = load_config()
    actions, warnings, done = [], [], []
    for path in paths or []:
        p = Path(os.path.realpath(os.path.expanduser(path)))
        r = resolve_project(str(p), cfg) if p.is_dir() else None
        if not p.is_dir():
            warnings.append(f"không có thư mục {_short_path(p)}")
        elif not r or r["name"] != name:
            if r and r["source"] == "marker" and not marker:
                warnings.append(f"{_short_path(p)} đang nhận tên '{r['name']}' từ {MARKER} (ưu tiên hơn config) — "
                                "truyền marker=true để sửa file đó")
                continue
            actions.append({"do": "add_path", "path": str(p)})
    cl, cx = claude_status(), codex_status()
    if not cl["ok"] or cl["skill"] == "missing":
        actions.append({"do": "install_claude", "why": "; ".join(cl["issues"]) or "chưa cài"})
    if codex and (not cx["ok"] or cx["skill"] == "missing"):
        actions.append({"do": "install_codex", "why": "; ".join(cx["issues"]) or "chưa cài"})
    info = None
    if not dry_run:
        for a in actions:
            if a["do"] == "add_path":
                done.append({**a, **add_project(con, name, a["path"], marker, None, extra=True)})
            else:
                cmd = [sys.executable, str(ROOT / "install.py")] + (["codex"] if a["do"] == "install_codex" else [])
                r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=600, **_NOWIN)
                done.append({**a, "ok": r.returncode == 0, "output": (r.stdout + r.stderr).strip()[-1500:]})
    info = project_info(con, name)
    for pth in info["paths"]:
        for o in pth["overrides"]:
            warnings.append(f"{pth['path']}: {'repo tắt hook' if o['kind'] == 'hooks_disabled' else 'repo tắt MCP'} "
                            f"({o['file']}) — {o['fix']}")
    res = {"ok": all(d.get("ok", True) for d in done), "name": name, "dry_run": dry_run,
           "actions": actions if dry_run else done, "warnings": warnings, "status": info["status"], "paths": info["paths"]}
    if any(a["do"].startswith("install_") for a in (actions if not dry_run else [])):
        res["next"] = "Hook mới áp dụng từ phiên Claude kế tiếp; MCP cài lại thì /mcp → reconnect agent_tasks nếu cần."
    if not actions:
        res["note"] = "Không có gì phải sửa."
    return res


# ───────────────────────── plan / task ─────────────────────────

def create_plan(con, title, goal=None, source=None, repo=None, tasks=None, actor=None, context=None,
                docs=None, due=None) -> dict:
    """tasks: [{key,title,description,acceptance,parent,depends_on:[key|T<id>],scope:[path],priority,repo,
    assignee:'agent'|'human', docs:[path|url], start/due:'YYYY-MM-DD [HH:MM]'|'DD/MM'}]"""
    tasks = tasks or []
    with tx(con):
        ts = now()
        cur = con.execute("INSERT INTO plans(title,goal,context,source,docs,repo,due_at,created_at,updated_at) "
                          "VALUES(?,?,?,?,?,?,?,?,?)",
                          (title, goal, context, source, json.dumps(list(docs or []), ensure_ascii=False), repo,
                           parse_due(due), ts, ts))
        plan_id = cur.lastrowid
        _event(con, None, plan_id, "plan_created", title, actor=actor)
        keymap = _insert_tasks(con, plan_id, tasks, repo, actor)
    return {"plan_id": f"P{plan_id}", "tasks": {k: f"T{v}" for k, v in keymap.items()},
            "report": report(con, plan_id)}


def _insert_tasks(con, plan_id, tasks, default_repo, actor):
    keymap: dict[str, int] = {}
    ts = now()
    keys = [t.get("key") for t in tasks if t.get("key")]
    if len(keys) != len(set(keys)):
        raise TaskError("key task bị trùng")
    # lượt 1: tạo task (cha trước con nhờ xử lý theo thứ tự + lượt 2 gắn parent)
    for i, t in enumerate(tasks):
        if not t.get("title"):
            raise TaskError(f"task #{i} thiếu title")
        cur = con.execute(
            "INSERT INTO tasks(plan_id,key,title,description,acceptance,repo,scope,priority,assignee,docs,due_at,"
            "start_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (plan_id, t.get("key"), t["title"], t.get("description"), t.get("acceptance"),
             t.get("repo") or default_repo, json.dumps(t.get("scope") or [], ensure_ascii=False),
             int(t.get("priority") or 2), norm_assignee(t.get("assignee")),
             json.dumps(t.get("docs") or [], ensure_ascii=False), parse_due(t.get("due")),
             parse_start(t.get("start")), ts, ts))
        keymap[t.get("key") or f"#{i}"] = cur.lastrowid
        _event(con, cur.lastrowid, plan_id, "created", t["title"], actor=actor)

    def ref(v):
        if isinstance(v, str) and v in keymap:
            return keymap[v]
        return tid(v)

    for i, t in enumerate(tasks):
        me = keymap[t.get("key") or f"#{i}"]
        if t.get("parent"):
            con.execute("UPDATE tasks SET parent_id=? WHERE id=?", (ref(t["parent"]), me))
        for d in t.get("depends_on") or []:
            _add_dep(con, me, ref(d))
    return keymap


def add_tasks(con, plan_id, tasks, actor=None) -> dict:
    plan_id = pid(plan_id)
    with tx(con):
        p = con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
        if not p:
            raise TaskError(f"không có plan P{plan_id}")
        keymap = _insert_tasks(con, plan_id, tasks, p["repo"], actor)
        for v in keymap.values():
            r = _task_row(con, v)
            if r["parent_id"]:
                _rollup_parent(con, r["parent_id"], actor)
    return {"tasks": {k: f"T{v}" for k, v in keymap.items()}}


def update_task(con, task_id, actor=None, **f) -> dict:
    """Sửa thông tin (không đổi trạng thái thực thi): title, description, acceptance, priority, scope, parent,
    assignee, docs (thay toàn bộ), add_docs, due ('' = xoá hạn), start ('' = xoá), add_depends_on, remove_depends_on."""
    task_id = tid(task_id)
    with tx(con):
        r = _task_row(con, task_id)
        sets, vals = [], []
        for k in ("title", "description", "acceptance", "priority", "repo"):
            if f.get(k) is not None:
                sets.append(f"{k}=?")
                vals.append(f[k])
        if f.get("scope") is not None:
            sets.append("scope=?")
            vals.append(json.dumps(f["scope"], ensure_ascii=False))
        if f.get("due") is not None:
            sets.append("due_at=?")
            vals.append(parse_due(f["due"]))
        if f.get("start") is not None:
            sets.append("start_at=?")
            vals.append(parse_start(f["start"]))
        if f.get("assignee") is not None:
            sets.append("assignee=?")
            vals.append(norm_assignee(f["assignee"]))
        if f.get("docs") is not None or f.get("add_docs"):
            docs = list(f["docs"]) if f.get("docs") is not None else json.loads(r["docs"] or "[]")
            docs += [x for x in f.get("add_docs") or [] if x not in docs]
            sets.append("docs=?")
            vals.append(json.dumps(docs, ensure_ascii=False))
        if f.get("parent") is not None:
            sets.append("parent_id=?")
            vals.append(tid(f["parent"]) if f["parent"] else None)
        if sets:
            con.execute(f"UPDATE tasks SET {','.join(sets)}, updated_at=? WHERE id=?", (*vals, now(), task_id))
        for d in f.get("add_depends_on") or []:
            _add_dep(con, task_id, tid(d))
        for d in f.get("remove_depends_on") or []:
            con.execute("DELETE FROM deps WHERE task_id=? AND depends_on=?", (task_id, tid(d)))
        _event(con, task_id, r["plan_id"], "edited", ", ".join(k for k, v in f.items() if v is not None), actor=actor)
        return task_dict(con, _task_row(con, task_id))


def start_task(con, task_id, actor, session_id=None, force=False) -> dict:
    task_id = tid(task_id)
    with tx(con):
        r = _task_row(con, task_id)
        if _children(con, task_id):
            raise TaskError(f"T{task_id} có task con — hãy start từng task con")
        if (r["assignee"] or "agent") == "human" and not force:
            raise TaskError(f"T{task_id} là việc của Người (assignee=human) — agent không nhận. "
                            "Chọn task khác, hoặc task_update(assignee='agent') nếu user giao lại cho AI")
        if r["status"] == "in_progress" and r["owner"] == actor:
            return {"ok": True, "note": "đã đang làm", "task": task_dict(con, r)}
        if r["status"] == "in_progress" and not force:
            raise TaskError(f"T{task_id} đang do '{r['owner']}' làm (cập nhật {fmt_ts(r['last_event_at'])}). "
                           "Chọn task khác (task_next) hoặc force=true nếu chắc phiên kia đã chết")
        if r["status"] in CLOSED and not force:
            raise TaskError(f"T{task_id} đã {r['status']} — dùng task_set_status để mở lại")
        if r["status"] == "blocked" and not force:
            raise TaskError(f"T{task_id} đang blocked: {r['blocked_reason']}")
        ok, waiting = _deps_done(con, task_id)
        if not ok and not force:
            raise TaskError(f"T{task_id} chưa chạy được, còn chờ: {', '.join(waiting)}")
        anc = [a for a in _ancestors(con, task_id) if a["status"] in ("blocked", "cancelled")]
        if anc and not force:
            raise TaskError(f"task cha T{anc[0]['id']} đang {anc[0]['status']}")
        ts = now()
        con.execute("UPDATE tasks SET status='in_progress', owner=?, session_id=COALESCE(?,session_id), "
                    "started_at=COALESCE(started_at,?), finished_at=NULL, blocked_reason=NULL, updated_at=? "
                    "WHERE id=?", (actor, session_id, ts, ts, task_id))
        _event(con, task_id, r["plan_id"], "started", f"bắt đầu bởi {actor}" + (" (force)" if force else ""),
               r["progress"], actor, session_id)
        _autoresolve(con, task_id, "in_progress", actor)
        _rollup_parent(con, r["parent_id"], actor, session_id)
        return {"ok": True, "task": task_dict(con, _task_row(con, task_id), detail=True)}


def progress_task(con, task_id, message, percent=None, milestone=False, actor=None, session_id=None) -> dict:
    task_id = tid(task_id)
    if not message:
        raise TaskError("message bắt buộc")
    with tx(con):
        r = _task_row(con, task_id)
        if r["status"] != "in_progress":
            raise TaskError(f"T{task_id} đang {r['status']} — gọi task_start trước khi báo tiến độ")
        if percent is not None:
            percent = max(0, min(99, int(percent)))
            con.execute("UPDATE tasks SET progress=? WHERE id=?", (percent, task_id))
        _event(con, task_id, r["plan_id"], "milestone" if milestone else "progress", message,
               percent if percent is not None else r["progress"], actor or r["owner"], session_id)
        _rollup_parent(con, r["parent_id"], actor, session_id)
    return {"ok": True}


def finish_task(con, task_id, status, summary, outputs=None, actor=None, session_id=None,
                why=None, action=None) -> dict:
    """Kết thúc lượt làm: done | failed | blocked | paused.
    why/action (khi blocked/failed/paused): lý do + việc người điều phối cần làm/chốt → hiện ở mục Cần chú ý."""
    task_id = tid(task_id)
    if status not in ("done", "failed", "blocked", "paused"):
        raise TaskError("status phải là done | failed | blocked | paused")
    if not summary or len(summary.strip()) < 5:
        raise TaskError("summary bắt buộc: kết quả / lý do / bước tiếp theo")
    with tx(con):
        r = _task_row(con, task_id)
        if status == "done":
            open_kids = [f"T{k['id']}" for k in _children(con, task_id) if k["status"] not in CLOSED]
            if open_kids:
                raise TaskError(f"còn task con chưa xong: {', '.join(open_kids)}")
        ts = now()
        con.execute(
            "UPDATE tasks SET status=?, summary=?, outputs=?, progress=CASE WHEN ?='done' THEN 100 ELSE progress END,"
            " blocked_reason=CASE WHEN ?='blocked' THEN ? ELSE NULL END,"
            " finished_at=CASE WHEN ? IN ('done','failed') THEN ? ELSE NULL END, updated_at=? WHERE id=?",
            (status, summary, json.dumps(outputs or [], ensure_ascii=False), status, status, summary,
             status, ts, ts, task_id))
        _event(con, task_id, r["plan_id"], status, summary, 100 if status == "done" else r["progress"],
               actor or r["owner"], session_id, {"outputs": outputs} if outputs else None)
        _autoresolve(con, task_id, status, actor)
        if status != "done" and (why or action):
            label = {"blocked": "bị chặn", "failed": "làm lỗi", "paused": "tạm dừng giữa chừng"}[status]
            _raise_alert(con, task_id, r["plan_id"], status, f"{r['title']} — {label}",
                         why or _short(summary), action, actor or r["owner"])
        _rollup_parent(con, r["parent_id"], actor, session_id)
        unlocked = []
        if status == "done":
            for (dep_id,) in con.execute("SELECT task_id FROM deps WHERE depends_on=?", (task_id,)).fetchall():
                d = _task_row(con, dep_id)
                cand = [d] + [k for k in con.execute(
                    "WITH RECURSIVE sub(id) AS (SELECT id FROM tasks WHERE parent_id=? "
                    "UNION SELECT t.id FROM tasks t JOIN sub ON t.parent_id=sub.id) "
                    "SELECT * FROM tasks WHERE id IN sub", (dep_id,))]
                for x in cand:
                    if x["status"] in ("todo", "paused") and not _children(con, x["id"]) \
                            and _deps_done(con, x["id"])[0]:
                        unlocked.append(f"T{x['id']} {x['title']}")
    return {"ok": True, "unlocked": unlocked}


def _silent_stale(r, stale, ts_now) -> bool:
    """Task đang chạy im lặng quá lâu. Việc của Người kéo dài nhiều ngày, không ghi tiến độ → không tính."""
    return (r["status"] == "in_progress" and (r["assignee"] or "agent") != "human"
            and ts_now - (r["last_event_at"] or r["updated_at"] or ts_now) > stale)


def set_status(con, task_id, status, reason=None, actor=None) -> dict:
    """Điều phối thủ công: reopen (todo), cancel, block, unblock, release (trả task về hàng chờ)."""
    task_id = tid(task_id)
    if status not in STATUSES:
        raise TaskError(f"status ∈ {STATUSES}")
    with tx(con):
        r = _task_row(con, task_id)
        ts = now()
        owner = None if status in ("todo",) else r["owner"]
        if status == "in_progress" and not owner:  # nhận tay từ dashboard: Người làm / người điều phối
            owner = "human" if r["assignee"] == "human" else (actor or "dashboard")
        con.execute("UPDATE tasks SET status=?, owner=?, blocked_reason=?, updated_at=?, "
                    "started_at=COALESCE(started_at, CASE WHEN ?='in_progress' THEN ? END), "
                    "finished_at=CASE WHEN ? IN ('done','cancelled','failed') THEN ? ELSE NULL END,"
                    "progress=CASE WHEN ?='done' THEN 100 ELSE progress END WHERE id=?",
                    (status, owner, reason if status == "blocked" else None, ts, status, ts, status, ts, status,
                     task_id))
        _event(con, task_id, r["plan_id"], "status", f"{r['status']} → {status}" + (f": {reason}" if reason else ""),
               actor=actor)
        if status != r["status"]:
            _autoresolve(con, task_id, status, actor)
        _rollup_parent(con, r["parent_id"], actor)
        return task_dict(con, _task_row(con, task_id))


def note(con, task_id, message, actor=None) -> dict:
    task_id = tid(task_id)
    with tx(con):
        r = _task_row(con, task_id)
        _event(con, task_id, r["plan_id"], "note", message, actor=actor)
    return {"ok": True}


def get_task(con, task_id) -> dict:
    return task_dict(con, _task_row(con, tid(task_id)), detail=True)


# ───────────────────────── batch ─────────────────────────

_UPDATE_FIELDS = ("title", "description", "acceptance", "priority", "scope", "parent", "add_depends_on",
                  "remove_depends_on", "assignee", "docs", "add_docs", "due", "start")
_BATCH_OPS = {  # op -> trường được phép (ngoài op/task_id/task_ids/agent)
    "update": _UPDATE_FIELDS,
    "set_status": ("status", "reason"),
    "finish": ("status", "summary", "outputs", "why", "action"),
    "progress": ("message", "percent", "milestone"),
    "note": ("message",),
    "start": ("force",),
}


def _batch_one(con, op, task_id, o, actor, session_id) -> dict:
    a = o.get("agent") or actor
    if op == "update":
        r = update_task(con, task_id, a, **{k: o[k] for k in _UPDATE_FIELDS if k in o})
        return {"status": r["status"], "due": r["due"], "start": r["start"]}
    if op == "set_status":
        r = set_status(con, task_id, o.get("status"), o.get("reason"), a)
        return {"status": r["status"]}
    if op == "finish":
        r = finish_task(con, task_id, o.get("status"), o.get("summary"), o.get("outputs"), o.get("agent"),
                        session_id, o.get("why"), o.get("action"))
        return {"status": o.get("status"), "unlocked": r["unlocked"]}
    if op == "progress":
        progress_task(con, task_id, o.get("message"), o.get("percent"), bool(o.get("milestone")), o.get("agent"),
                      session_id)
        return {}
    if op == "note":
        note(con, task_id, o.get("message"), a)
        return {}
    r = start_task(con, task_id, a, session_id, bool(o.get("force")))  # op == "start"
    return {"status": r["task"]["status"]}


def batch_tasks(con, ops, atomic=False, actor="main", session_id=None) -> dict:
    """Nhiều thao tác trên nhiều task trong một lần gọi. ops: [{op, task_id | task_ids:[...], ...trường của op}].
    op: update | set_status | finish | progress | note | start (trường như tool đơn tương ứng).
    task_ids = áp cùng thao tác cho nhiều task. atomic=True: một lệnh lỗi → huỷ toàn bộ;
    False (mặc định): lệnh lỗi bị bỏ qua, các lệnh còn lại vẫn ghi, kết quả từng lệnh ở results."""
    if not isinstance(ops, list) or not ops:
        raise TaskError("ops phải là danh sách khác rỗng")
    # kiểm trước cú pháp toàn bộ lệnh, để lỗi gõ sai không ghi dở nửa chừng
    steps = []
    for i, o in enumerate(ops):
        if not isinstance(o, dict):
            raise TaskError(f"ops[{i}] phải là object")
        op = o.get("op")
        if op not in _BATCH_OPS:
            raise TaskError(f"ops[{i}].op={op!r} không hợp lệ — chọn: {', '.join(_BATCH_OPS)}")
        bad = set(o) - {"op", "task_id", "task_ids", "agent", *_BATCH_OPS[op]}
        if bad:
            raise TaskError(f"ops[{i}] ({op}) có trường lạ: {', '.join(sorted(bad))}")
        ids = o.get("task_ids") or ([o["task_id"]] if o.get("task_id") is not None else [])
        if isinstance(ids, (str, int)):
            ids = [ids]
        if not ids:
            raise TaskError(f"ops[{i}] ({op}) thiếu task_id/task_ids")
        steps += [(i, op, f"T{tid(t)}", o) for t in ids]

    results, unlocked = [], []

    def run_all():
        for i, op, t, o in steps:
            try:
                res = {"i": i, "op": op, "task_id": t, "ok": True, **_batch_one(con, op, t, o, actor, session_id)}
            except TaskError as e:
                if atomic:
                    raise TaskError(f"ops[{i}] {op} {t}: {e} — đã huỷ toàn bộ batch (atomic)") from None
                res = {"i": i, "op": op, "task_id": t, "ok": False, "error": str(e)}
            unlocked.extend(res.pop("unlocked", []))
            results.append(res)

    if atomic:
        with tx(con):
            run_all()
    else:
        run_all()
    failed = sum(1 for r in results if not r["ok"])
    out = {"ok": failed == 0, "applied": len(results) - failed, "failed": failed, "results": results}
    if unlocked:
        out["unlocked"] = list(dict.fromkeys(x for x in unlocked if x.split(" ", 1)[0] not in
                                             {r["task_id"] for r in results if r["op"] == "finish" and r["ok"]}))
    return out


def list_tasks(con, plan_id=None, status=None, repo=None, owner=None, active_only=False) -> list[dict]:
    """active_only: chỉ task thuộc plan đang mở (bỏ plan đã đóng)."""
    q, a = "SELECT * FROM tasks WHERE 1=1", []
    if active_only:
        q += " AND plan_id IN (SELECT id FROM plans WHERE status='active')"
    if plan_id:
        q += " AND plan_id=?"
        a.append(pid(plan_id))
    if status:
        sts = [status] if isinstance(status, str) else list(status)
        q += f" AND status IN ({','.join('?' * len(sts))})"
        a += sts
    if repo:
        q += " AND repo=?"
        a.append(repo)
    if owner:
        q += " AND owner=?"
        a.append(owner)
    return [task_dict(con, r) for r in con.execute(q + " ORDER BY plan_id, priority, id", a)]


def _scope_overlap(a: list[str], b: list[str]) -> bool:
    def norm(p):
        return p.rstrip("/*").rstrip("/")
    for x in a:
        for y in b:
            x2, y2 = norm(x), norm(y)
            if x2 == y2 or x2.startswith(y2 + "/") or y2.startswith(x2 + "/"):
                return True
    return False


def ready_tasks(con, plan_id=None, limit=10, repo=None, include_human=False) -> dict:
    """Task lá sẵn sàng chạy: todo/paused, phụ thuộc xong, cha không bị chặn,
    scope không đụng task đang chạy. Chọn tham lam thành 1 'đợt song song' không đụng scope nhau.
    Mặc định bỏ task của Người (assignee=human) — agent không nhận; dashboard truyền include_human=True."""
    q, a = "SELECT * FROM tasks WHERE status IN ('todo','paused')", []
    if not include_human:
        q += " AND COALESCE(assignee,'agent')<>'human'"
    if plan_id:
        q += " AND plan_id=?"
        a.append(pid(plan_id))
    if repo:
        q += " AND repo=?"
        a.append(repo)
    running = con.execute("SELECT id, scope FROM tasks WHERE status='in_progress'").fetchall()
    run_scopes = [(r["id"], json.loads(r["scope"] or "[]")) for r in running]
    ready, conflict = [], []
    rows = con.execute(q + " ORDER BY priority, id", a).fetchall()
    rows.sort(key=lambda r: (r["priority"] or 2, _eff_due(con, r)[0] or 9e12, r["id"]))  # cùng ưu tiên: hạn gần trước
    for r in rows:
        if _children(con, r["id"]):
            continue
        if not _deps_done(con, r["id"])[0]:
            continue
        if any(x["status"] in ("blocked", "cancelled") for x in _ancestors(con, r["id"])):
            continue
        sc = json.loads(r["scope"] or "[]")
        hit = [f"T{i}" for i, s in run_scopes if _scope_overlap(sc, s)]
        (conflict if hit else ready).append((r, sc, hit))
    batch, used = [], []
    for r, sc, _ in ready:
        if any(_scope_overlap(sc, u) for u in used):
            continue
        batch.append(task_dict(con, r))
        used.append(sc)
        if len(batch) >= limit:
            break
    later = [f"T{r['id']}" for r, _, _ in ready if f"T{r['id']}" not in {b["id"] for b in batch}]
    return {"parallel_batch": batch,
            "ready_but_scope_overlap_in_batch": later,
            "ready_but_conflict_running": [{"id": f"T{r['id']}", "conflicts_with": h} for r, _, h in conflict]}


def waves(con, plan_id) -> list[list[str]]:
    """Chia task lá chưa đóng thành các đợt theo độ sâu phụ thuộc (đợt cùng số = có thể song song)."""
    plan_id = pid(plan_id)
    rows = con.execute("SELECT * FROM tasks WHERE plan_id=?", (plan_id,)).fetchall()
    level: dict[int, int] = {}

    def lv(i, stack=()):
        if i in level:
            return level[i]
        if i in stack:
            return 0
        kids = [k["id"] for k in _children(con, i)]
        if kids:  # task cha xong khi task con cuối xong
            level[i] = max(lv(k, stack + (i,)) for k in kids)
            return level[i]
        ds = _deps(con, i) + [d for a in _ancestors(con, i) for d in _deps(con, a["id"])]
        level[i] = 1 + max((lv(d, stack + (i,)) for d in ds), default=-1)
        return level[i]

    for r in rows:
        lv(r["id"])
    out: dict[int, list[str]] = {}
    for r in rows:
        if r["status"] in CLOSED or _children(con, r["id"]):
            continue
        out.setdefault(level[r["id"]], []).append(f"T{r['id']}")
    return [out[k] for k in sorted(out)]


def list_plans(con, include_closed=False) -> list[dict]:
    q = "SELECT * FROM plans" + ("" if include_closed else " WHERE status='active'") + " ORDER BY id DESC"
    out = []
    for p in con.execute(q):
        cnt = dict(con.execute("SELECT status, COUNT(*) FROM tasks WHERE plan_id=? AND id NOT IN "
                               "(SELECT DISTINCT parent_id FROM tasks WHERE parent_id IS NOT NULL) GROUP BY status",
                               (p["id"],)).fetchall())
        total = sum(cnt.values())
        dues = [(_due_state(_eff_due(con, r)[0], r["status"])) for r in con.execute(
            "SELECT * FROM tasks WHERE plan_id=? AND status NOT IN ('done','cancelled') AND id NOT IN "
            "(SELECT DISTINCT parent_id FROM tasks WHERE parent_id IS NOT NULL)", (p["id"],)).fetchall()]
        out.append({"id": f"P{p['id']}", "title": p["title"], "repo": p["repo"], "status": p["status"],
                    "source": p["source"], "counts": cnt, "total": total,
                    "overdue": dues.count("overdue"), "due_soon": dues.count("soon"),
                    "pct_done": round(100 * cnt.get("done", 0) / total) if total else 0,
                    "created": fmt_ts(p["created_at"])})
    return out


def _plan_row(con, plan_id) -> sqlite3.Row:
    r = con.execute("SELECT * FROM plans WHERE id=?", (pid(plan_id),)).fetchone()
    if not r:
        raise TaskError(f"không có plan {plan_id}")
    return r


def update_plan(con, plan_id, actor=None, **f) -> dict:
    """Sửa thông tin plan: title, goal, context, source, repo; docs (thay toàn bộ), add_docs (thêm vào);
    due = deadline cả plan ('' = xoá)."""
    r = _plan_row(con, plan_id)
    with tx(con):
        sets, vals = [], []
        for k in ("title", "goal", "context", "source", "repo"):
            if f.get(k) is not None:
                sets.append(f"{k}=?")
                vals.append(f[k] or None if k != "title" else f[k])
        if f.get("docs") is not None or f.get("add_docs"):
            docs = list(f["docs"]) if f.get("docs") is not None else json.loads(r["docs"] or "[]")
            docs += [x for x in f.get("add_docs") or [] if x not in docs]
            sets.append("docs=?")
            vals.append(json.dumps(docs, ensure_ascii=False))
        if f.get("due") is not None:
            sets.append("due_at=?")
            vals.append(parse_due(f["due"]))
        if f.get("repo") is not None and (f["repo"] or None) != r["repo"]:
            # chuyển plan sang project khác: task đang theo project của plan đi theo
            con.execute("UPDATE tasks SET repo=? WHERE plan_id=? AND repo IS ?", (f["repo"] or None, r["id"], r["repo"]))
        if sets:
            con.execute(f"UPDATE plans SET {','.join(sets)}, updated_at=? WHERE id=?", (*vals, now(), r["id"]))
            _event(con, None, r["id"], "plan_edited", ", ".join(k for k, v in f.items() if v is not None), actor=actor)
    return get_plan(con, plan_id)


def get_plan(con, plan_id) -> dict:
    """Chi tiết plan: mục tiêu, bối cảnh, tài liệu, metadata, thống kê task, đợt song song, mốc thời gian."""
    r = _plan_row(con, plan_id)
    p = next((x for x in list_plans(con, include_closed=True) if x["id"] == f"P{r['id']}"), {})
    leaves = con.execute("SELECT * FROM tasks WHERE plan_id=? AND id NOT IN "
                         "(SELECT DISTINCT parent_id FROM tasks WHERE parent_id IS NOT NULL)", (r["id"],)).fetchall()
    starts = [x["start_at"] for x in leaves if x["start_at"]]
    dues = [d for d in (_eff_due(con, x)[0] for x in leaves) if d]
    acts = [x["started_at"] for x in leaves if x["started_at"]]
    owners = sorted({x["owner"] for x in leaves if x["owner"]})
    repos = sorted({x["repo"] for x in leaves if x["repo"]} | ({r["repo"]} if r["repo"] else set()))
    last = con.execute("SELECT MAX(ts) FROM events WHERE plan_id=?", (r["id"],)).fetchone()[0]
    created_by = con.execute("SELECT actor FROM events WHERE plan_id=? AND kind='plan_created' ORDER BY id LIMIT 1",
                             (r["id"],)).fetchone()
    return {**p, "id": f"P{r['id']}", "title": r["title"], "goal": r["goal"], "context": r["context"],
            "source": r["source"], "docs": json.loads(r["docs"] or "[]"), "repo": r["repo"],
            "repo_path": _repo_path(con, r["repo"]), "status": r["status"],
            "created": fmt_ts(r["created_at"]), "updated": fmt_ts(r["updated_at"]), "last_event": fmt_ts(last),
            "created_by": created_by["actor"] if created_by else None,
            "planned_start": fmt_start(min(starts)) if starts else None,
            "planned_due": fmt_due(max(dues)) if dues else None,
            "due": fmt_due(r["due_at"]),
            "due_state": _due_state(r["due_at"], "done" if r["status"] != "active" else "todo"),
            "due_in_h": round((r["due_at"] - now()) / 3600, 1) if r["due_at"] else None,
            "late_tasks": sum(1 for x in leaves if r["due_at"] and x["status"] not in CLOSED
                              and (_eff_due(con, x)[0] or 0) > r["due_at"]),
            "actual_start": fmt_ts(min(acts)) if acts else None,
            "human_tasks": sum(1 for x in leaves if x["assignee"] == "human"),
            "owners": owners, "repos": repos, "waves": waves(con, r["id"])}


def set_plan_status(con, plan_id, status) -> dict:
    with tx(con):
        con.execute("UPDATE plans SET status=?, updated_at=? WHERE id=?", (status, now(), pid(plan_id)))
        _event(con, None, pid(plan_id), "plan_status", status)
    return {"ok": True}


def report(con, plan_id=None) -> dict:
    """Báo cáo cho người điều phối: số lượng, đang chạy (kèm stale), bị chặn, lỗi, sẵn sàng tiếp theo."""
    tasks = list_tasks(con, plan_id, active_only=not plan_id)  # xem tất cả: bỏ plan đã đóng, khớp tab Tổng quan
    leaves = [t for t in tasks if not t["has_children"]]
    cnt: dict[str, int] = {}
    for t in leaves:
        cnt[t["status"]] = cnt.get(t["status"], 0) + 1
    waiting = [t for t in leaves if t["status"] in ("todo", "paused") and t.get("waiting_on")]
    nxt = ready_tasks(con, plan_id, limit=10)
    attention = attention_items(con, plan_id)
    human_ready = [f"{t['id']} {t['title']}" for t in leaves if t["assignee"] == "human"
                   and t["status"] in ("todo", "paused") and not t.get("waiting_on")]
    total = len(leaves)
    return {
        "plan": f"P{pid(plan_id)}" if plan_id else "ALL",
        "total": total, "counts": cnt,
        "pct_done": round(100 * cnt.get("done", 0) / total) if total else 0,
        "in_progress": [{k: t[k] for k in ("id", "title", "owner", "progress", "updated", "stale")}
                        for t in leaves if t["status"] == "in_progress"],
        "attention": attention,
        "next_parallel_batch": [f"{t['id']} {t['title']}" for t in nxt["parallel_batch"]],
        "waiting_on_deps": len(waiting),
        "human_ready": human_ready,
        "waves": waves(con, plan_id) if plan_id else None,
        "autopilot": [_autorun_dict(con, r) for r in _active_runs(con, plan_id=plan_id)],
    }


def recent_events(con, limit=50, plan_id=None, since_id=0) -> list[dict]:
    q, a = "SELECT e.*, t.title FROM events e LEFT JOIN tasks t ON t.id=e.task_id WHERE e.id>?", [since_id]
    if plan_id:
        q += " AND e.plan_id=?"
        a.append(pid(plan_id))
    q += " ORDER BY e.ts DESC, e.id DESC LIMIT ?"
    a.append(limit)
    return [dict(id=e["id"], ts=fmt_ts(e["ts"]), task=f"T{e['task_id']}" if e["task_id"] else None,
                 title=e["title"], plan=f"P{e['plan_id']}" if e["plan_id"] else None, kind=e["kind"],
                 message=e["message"], progress=e["progress"], actor=e["actor"])
            for e in con.execute(q, a)]


# ───────────────────────── cần chú ý: Cái gì? / Tại sao? / Cần làm gì? ─────────────────────────

def _short(s, n=180) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def _raise_alert(con, task_id, plan_id, kind, what, why, action, actor):
    ts = now()
    con.execute("UPDATE alerts SET resolved_at=?, resolved_by=?, resolution='thay bằng mục mới' "
                "WHERE resolved_at IS NULL AND task_id IS ? AND kind=? AND kind<>'custom'", (ts, actor, task_id, kind))
    cur = con.execute("INSERT INTO alerts(task_id,plan_id,kind,what,why,action,actor,created_at) VALUES(?,?,?,?,?,?,?,?)",
                      (task_id, plan_id, kind, what, why, action, actor, ts))
    _event(con, task_id, plan_id, "alert", _short(what or why, 120), actor=actor)
    return cur.lastrowid


def raise_alert(con, what, why, action, task_id=None, plan_id=None, actor=None) -> dict:
    """Mục 'cần quyết' do agent/người tạo (vd. cần user chốt phương án). Tự đóng khi task xong/huỷ."""
    if not (what and why and action):
        raise TaskError("cần đủ what (cái gì), why (tại sao), action (cần làm gì / phương án cần chốt)")
    with tx(con):
        t = _task_row(con, tid(task_id)) if task_id else None
        aid = _raise_alert(con, t["id"] if t else None, t["plan_id"] if t else (pid(plan_id) if plan_id else None),
                           "custom", what, why, action, actor)
    return {"ok": True, "alert_id": f"A{aid}"}


def _auto_key(t: dict, r) -> str:
    """Dấu vân tay của mục tự sinh: đổi khi tình huống đổi → mục đã ẩn sẽ hiện lại nếu có diễn biến mới."""
    basis = r["last_event_at"] if t["kind"] == "stale" else (r["blocked_reason"] or r["summary"] or "")
    return f"{t['kind']}:{r['id']}:{zlib.crc32(str(basis).encode()):x}"


def attention_items(con, plan_id=None) -> list[dict]:
    """Danh sách cần chú ý, mỗi mục: what (cái gì) · why (tại sao) · action (cần làm gì).
    Nguồn: (1) mục do agent/người tạo (bảng alerts, còn mở); (2) mục tự sinh từ trạng thái task —
    blocked/failed/paused/im lặng. Mục tự sinh tự biến mất khi trạng thái task đổi; ẩn tay bằng resolve_alert."""
    q, a = ("SELECT al.*, t.title, t.key FROM alerts al LEFT JOIN tasks t ON t.id=al.task_id "
            "LEFT JOIN plans p ON p.id=al.plan_id WHERE al.resolved_at IS NULL AND al.kind<>'dismiss'"), []
    if plan_id:
        q += " AND al.plan_id=?"
        a.append(pid(plan_id))
    else:
        q += " AND (p.status IS NULL OR p.status='active')"
    out, explicit = [], set()
    for x in con.execute(q + " ORDER BY al.id DESC", a):
        explicit.add((x["task_id"], x["kind"]))
        out.append({"id": f"A{x['id']}", "kind": x["kind"], "task": f"T{x['task_id']}" if x["task_id"] else None,
                    "plan": f"P{x['plan_id']}" if x["plan_id"] else None, "title": x["title"],
                    "what": x["what"], "why": x["why"], "action": x["action"],
                    "since": fmt_ts(x["created_at"]), "by": x["actor"]})
        if x["kind"] in ("blocked", "failed", "paused") and x["title"]:  # dòng "cái gì" chuẩn → dashboard dịch được
            out[-1]["what_vars"] = {"title": x["title"]}
    dismissed = {r[0] for r in con.execute("SELECT akey FROM alerts WHERE kind='dismiss'")}
    sq = "SELECT * FROM tasks WHERE status IN ('blocked','failed','paused','in_progress') AND id NOT IN " \
         "(SELECT DISTINCT parent_id FROM tasks WHERE parent_id IS NOT NULL)"
    sa: list = []
    if plan_id:
        sq += " AND plan_id=?"
        sa.append(pid(plan_id))
    else:
        sq += " AND plan_id IN (SELECT id FROM plans WHERE status='active')"
    stale = load_config()["stale_minutes"] * 60
    ts_now = now()
    for r in con.execute(sq, sa).fetchall():
        st, tl = r["status"], r["title"]
        silent = ts_now - (r["last_event_at"] or r["updated_at"] or ts_now)
        if _silent_stale(r, stale, ts_now):
            kind = "stale"
            what = f"{tl} — đang chạy nhưng im lặng {round(silent / 3600, 1)} giờ"
            why = f"Phiên giữ task ({r['owner'] or '?'}) có thể đã dừng; task bị khoá, không phiên nào khác nhận được."
            action = "Xem phiên đó còn chạy không. Đã dừng → bấm 'Trả về hàng chờ' để agent khác nhận."
        elif st == "blocked":
            kind = "blocked"
            what = f"{tl} — bị chặn"
            why = _short(r["blocked_reason"]) or "Agent không ghi lý do."
            action = "Gỡ điều kiện chặn (trả lời / cấp quyền / chốt), rồi bấm 'Trả về hàng chờ'. Không cần nữa → 'Huỷ'."
        elif st == "failed":
            kind = "failed"
            what = f"{tl} — làm lỗi"
            why = _short(r["summary"]) or "Agent không ghi lý do."
            action = "Chốt 1 hướng: thử lại ('Trả về hàng chờ') · sửa plan/task · 'Huỷ'."
        elif st == "paused" and (r["assignee"] or "agent") != "human":
            kind = "paused"
            what = f"{tl} — tạm dừng giữa chừng"
            why = _short(r["summary"]) or "Phiên trước dừng khi chưa xong."
            action = "Không cần làm gì nếu muốn agent nhận lại (task_next sẽ giao). Không làm nữa → 'Huỷ'."
        else:
            continue
        if (r["id"], kind) in explicit:
            continue
        t = {"kind": kind}
        key = _auto_key(t, r)
        if key in dismissed:
            continue
        out.append({"id": "auto:" + key, "kind": kind, "task": f"T{r['id']}", "plan": f"P{r['plan_id']}",
                    "title": r["title"], "what": what, "why": why, "action": action,
                    "vars": {"title": r["title"], "owner": r["owner"], "hours": round(silent / 3600, 1),
                             "reason": _short(r["blocked_reason"] if st == "blocked" else r["summary"]) or None},
                    "since": fmt_ts(r["last_event_at"] or r["updated_at"]), "by": "auto"})
    # quá hạn: mọi task lá chưa đóng (kể cả việc của Người); tự hết khi task xong/huỷ hoặc dời hạn
    oq = ("SELECT * FROM tasks WHERE status NOT IN ('done','cancelled') AND id NOT IN "
          "(SELECT DISTINCT parent_id FROM tasks WHERE parent_id IS NOT NULL)")
    oa: list = []
    if plan_id:
        oq += " AND plan_id=?"
        oa.append(pid(plan_id))
    else:
        oq += " AND plan_id IN (SELECT id FROM plans WHERE status='active')"
    for r in con.execute(oq, oa).fetchall():
        due, src = _eff_due(con, r)
        if due is None or due >= ts_now:
            continue
        key = f"overdue:{r['id']}:{zlib.crc32(str(due).encode()):x}"
        if key in dismissed:
            continue
        late_d = round((ts_now - due) / 86400, 1)
        who = "Người" if (r["assignee"] or "agent") == "human" else (r["owner"] or "AI Agent")
        out.append({"id": "auto:" + key, "kind": "overdue", "task": f"T{r['id']}", "plan": f"P{r['plan_id']}",
                    "title": r["title"], "what": f"{r['title']} — quá hạn {late_d} ngày (hạn {fmt_due(due)})",
                    "why": f"Hạn đã qua mà task còn '{r['status']}' ({who}); việc phụ thuộc phía sau trễ theo.",
                    "action": "Làm/giao ngay, hoặc dời hạn (task_update due=…) nếu hạn cũ không còn đúng. Không cần nữa → 'Huỷ'.",
                    "since": fmt_due(due), "by": "auto",
                    "vars": {"title": r["title"], "days": late_d, "due": fmt_due(due), "status": r["status"],
                             "who": who, "from": src}})
    order = {"custom": 0, "overdue": 1, "failed": 2, "blocked": 3, "stale": 4, "paused": 5}
    return sorted(out, key=lambda x: order.get(x["kind"], 9))


def resolve_alert(con, alert_id, resolution=None, actor=None) -> dict:
    """Đóng mục cần chú ý: 'A<id>' (đánh dấu đã xử lý) hoặc 'auto:<key>' (ẩn đến khi tình huống đổi)."""
    s = str(alert_id).strip()
    with tx(con):
        if s.startswith("auto:"):
            key = s[5:]
            parts = key.split(":")
            if len(parts) != 3 or not parts[1].isdigit():
                raise TaskError(f"alert id không hợp lệ: {alert_id!r}")
            ts = now()
            r = con.execute("SELECT plan_id FROM tasks WHERE id=?", (int(parts[1]),)).fetchone()
            con.execute("INSERT INTO alerts(task_id,plan_id,kind,akey,actor,created_at,resolved_at,resolved_by,resolution)"
                        " VALUES(?,?,'dismiss',?,?,?,?,?,?)", (int(parts[1]), r["plan_id"] if r else None, key,
                                                              actor, ts, ts, actor, resolution or "đã ẩn"))
            # ghi nhật ký nhưng KHÔNG đụng last_event_at (không làm task 'im lặng' trông như vừa hoạt động)
            con.execute("INSERT INTO events(task_id,plan_id,ts,kind,message,actor) VALUES(?,?,?,?,?,?)",
                        (int(parts[1]), r["plan_id"] if r else None, ts, "alert_resolved",
                         f"ẩn mục cần chú ý ({parts[0]})" + (f": {resolution}" if resolution else ""), actor))
            return {"ok": True}
        n = s.upper().lstrip("A")
        if not n.isdigit():
            raise TaskError(f"alert id không hợp lệ: {alert_id!r}")
        x = con.execute("SELECT * FROM alerts WHERE id=?", (int(n),)).fetchone()
        if not x:
            raise TaskError(f"không có mục A{n}")
        if x["resolved_at"]:
            return {"ok": True, "note": "đã đóng từ trước"}
        con.execute("UPDATE alerts SET resolved_at=?, resolved_by=?, resolution=? WHERE id=?",
                    (now(), actor, resolution or "đã xử lý", int(n)))
        _event(con, x["task_id"], x["plan_id"], "alert_resolved",
               "đã xử lý: " + _short(x["what"], 80) + (f" — {resolution}" if resolution else ""), actor=actor)
    return {"ok": True}


# ───────────────────────── phiên (dùng bởi hook) ─────────────────────────

def session_touch(con, session_id, cwd=None, repo=None, turn=False, status="active", client=None):
    ts = now()
    with tx(con):
        con.execute("INSERT INTO sessions(session_id,cwd,repo,started_at,last_seen,turn_started_at,status,client) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET last_seen=excluded.last_seen,"
                    " cwd=COALESCE(excluded.cwd,cwd), repo=COALESCE(excluded.repo,repo), status=excluded.status,"
                    " client=COALESCE(excluded.client,client),"
                    " turn_started_at=CASE WHEN ? THEN excluded.turn_started_at ELSE turn_started_at END",
                    (session_id, cwd, repo, ts, ts, ts if turn else None, status, client, 1 if turn else 0))


def session_end(con, session_id, actor, reason):
    """Phiên kết thúc: task còn in_progress của phiên chuyển paused, phiên đánh dấu ended."""
    for r in session_tasks(con, session_id):
        finish_task(con, r["id"], "paused", reason, actor=actor, session_id=session_id)
    session_touch(con, session_id, status="ended")


def session_tasks(con, session_id, status=("in_progress",)) -> list[sqlite3.Row]:
    return con.execute(f"SELECT * FROM tasks WHERE session_id=? AND status IN ({','.join('?' * len(status))})",
                       (session_id, *status)).fetchall()


def bind_session(con, task_id, session_id):
    with tx(con):
        con.execute("UPDATE tasks SET session_id=? WHERE id=?", (session_id, tid(task_id)))
        con.execute("UPDATE events SET session_id=? WHERE task_id=? AND session_id IS NULL "
                    "AND id=(SELECT MAX(id) FROM events WHERE task_id=?)", (session_id, tid(task_id), tid(task_id)))


# ───────────────────────── chạy liên tục (autopilot) ─────────────────────────
# Một phiên bật "chạy liên tục" cho 1 plan (hoặc cả project): hook Stop không cho agent dừng lượt khi plan còn
# task agent sẵn sàng. Agent chỉ dừng ở điểm cần người: hết task agent làm được, hoặc gọi autopilot(action="stop").
# MCP server không biết session_id của Claude → run tạo ra chưa gắn phiên, hook PostToolUse gắn sau (như task_start).

def _autorun_dict(con, r) -> dict:
    return dict(id=f"R{r['id']}", plan=f"P{r['plan_id']}" if r["plan_id"] else None, repo=r["repo"],
                actor=r["actor"], allow=r["allow"], started=fmt_ts(r["started_at"]),
                ended=fmt_ts(r["ended_at"]), end_reason=r["end_reason"],
                session=(r["session_id"] or "")[:8] or None)


def autopilot_start(con, plan_id=None, repo=None, allow=None, actor=None, session_id=None) -> dict:
    if not plan_id and not repo:
        raise TaskError("cần plan_id (hoặc repo) để biết chạy liên tục trên plan nào")
    p = _plan_row(con, plan_id) if plan_id else None
    ts = now()
    with tx(con):
        if session_id:  # một phiên chỉ có 1 chế độ chạy liên tục
            con.execute("UPDATE autoruns SET ended_at=?, end_reason='thay bằng lượt chạy mới' "
                        "WHERE session_id=? AND ended_at IS NULL", (ts, session_id))
        cur = con.execute("INSERT INTO autoruns(session_id,plan_id,repo,actor,allow,started_at) VALUES(?,?,?,?,?,?)",
                          (session_id, p["id"] if p else None, None if p else repo, actor, allow, ts))
        if p:
            _event(con, None, p["id"], "autopilot", "bật chạy liên tục" + (f" — được phép: {allow}" if allow else ""),
                   actor=actor, session_id=session_id)
    nxt = ready_tasks(con, plan_id, limit=10, repo=None if plan_id else repo)
    return {"ok": True, "run_id": f"R{cur.lastrowid}",
            "next_parallel_batch": [f"{t['id']} {t['title']}" for t in nxt["parallel_batch"]],
            "rule": "Làm lần lượt: task_next → task_start → làm → task_finish → task_next… KHÔNG dừng hỏi giữa các "
                    "task. Task bị chặn ⇒ task_finish(blocked, why, action) rồi làm task khác. Chỉ dừng khi hết task "
                    "agent sẵn sàng, hoặc cần người xác nhận/làm tay ⇒ autopilot(action=\"stop\", reason) rồi báo user."}


def autopilot_bind(con, run_id, session_id):
    with tx(con):
        r = con.execute("SELECT * FROM autoruns WHERE id=?", (int(str(run_id).lstrip("Rr")),)).fetchone()
        if not r or r["ended_at"]:
            return
        con.execute("UPDATE autoruns SET ended_at=?, end_reason='thay bằng lượt chạy mới' "
                    "WHERE session_id=? AND ended_at IS NULL AND id<>?", (now(), session_id, r["id"]))
        con.execute("UPDATE autoruns SET session_id=? WHERE id=?", (session_id, r["id"]))


def _active_runs(con, session_id=None, run_id=None, plan_id=None):
    q, a = "SELECT * FROM autoruns WHERE ended_at IS NULL", []
    if run_id:
        q += " AND id=?"
        a.append(int(str(run_id).lstrip("Rr")))
    if session_id:
        q += " AND session_id=?"
        a.append(session_id)
    if plan_id:
        q += " AND plan_id=?"
        a.append(pid(plan_id))
    return con.execute(q + " ORDER BY id DESC", a).fetchall()


def autopilot_stop(con, reason, run_id=None, plan_id=None, actor=None, session_id=None) -> dict:
    """Tắt chạy liên tục. Không chỉ run_id/plan_id: tắt run của phiên này; không xác định được phiên thì
    tắt run mới nhất chưa gắn phiên hoặc run duy nhất đang bật."""
    if not reason or len(reason.strip()) < 3:
        raise TaskError("reason bắt buộc: dừng vì sao / cần người làm gì")
    rows = _active_runs(con, session_id=session_id, run_id=run_id, plan_id=plan_id)
    if not rows and not (run_id or plan_id or session_id):
        rows = _active_runs(con)
        rows = [r for r in rows if not r["session_id"]][:1] or (rows if len(rows) == 1 else [])
    if not rows:
        raise TaskError("không có lượt chạy liên tục nào đang bật khớp" +
                        ("" if (run_id or plan_id) else " — chỉ rõ run_id hoặc plan_id"))
    ts = now()
    with tx(con):
        for r in rows:
            con.execute("UPDATE autoruns SET ended_at=?, end_reason=? WHERE id=?", (ts, reason, r["id"]))
            if r["plan_id"]:
                _event(con, None, r["plan_id"], "autopilot", f"dừng chạy liên tục: {_short(reason, 160)}",
                       actor=actor, session_id=session_id)
    return {"ok": True, "stopped": [f"R{r['id']}" for r in rows]}


def autopilot_status(con, include_ended=False, limit=20) -> list[dict]:
    q = "SELECT * FROM autoruns" + ("" if include_ended else " WHERE ended_at IS NULL") + " ORDER BY id DESC LIMIT ?"
    return [_autorun_dict(con, r) for r in con.execute(q, (limit,))]


def _run_scope(r) -> tuple:
    return (r["plan_id"], None) if r["plan_id"] else (None, r["repo"])


def autopilot_hint(con, plan_id) -> dict | None:
    """Gợi ý đính vào kết quả task_finish khi plan đang chạy liên tục — để agent đi tiếp ngay."""
    rows = _active_runs(con, plan_id=plan_id) if plan_id else []
    if not rows:
        return None
    nxt = ready_tasks(con, plan_id, limit=5)["parallel_batch"]
    if nxt:
        return {"run_id": f"R{rows[0]['id']}", "next": [f"{t['id']} {t['title']}" for t in nxt],
                "do": "Chạy liên tục đang bật: task_start task kế tiếp ngay, không dừng lượt để hỏi."}
    return {"run_id": f"R{rows[0]['id']}", "next": [],
            "do": "Hết task agent sẵn sàng trong plan: autopilot(action='stop', reason=…còn chờ gì/ai) rồi báo user."}


def autopilot_check_stop(con, session_id) -> str | None:
    """Hook Stop: lý do chặn dừng (agent phải làm tiếp) hoặc None (được dừng).
    Chống lặp: đã chặn 1 lần mà từ đó phiên không động tới task nào ⇒ cho dừng (agent đang chờ người)."""
    rows = _active_runs(con, session_id=session_id)
    if not rows:
        return None
    r = rows[0]
    plan_id, repo = _run_scope(r)
    ts = now()
    if plan_id and _plan_row(con, plan_id)["status"] != "active":
        autopilot_stop(con, "plan đã đóng", run_id=r["id"], actor="hook", session_id=session_id)
        return None
    if r["last_block_at"]:
        moved = con.execute("SELECT 1 FROM events e JOIN tasks t ON t.id=e.task_id WHERE t.session_id=? AND e.ts>? "
                            "LIMIT 1", (session_id, r["last_block_at"])).fetchone()
        if not moved:
            return None
    nxt = ready_tasks(con, plan_id, limit=5, repo=repo)["parallel_batch"]
    if not nxt:
        q, a = "SELECT COUNT(*) FROM tasks WHERE status NOT IN ('done','cancelled')", []
        if plan_id:
            q += " AND plan_id=?"
            a.append(plan_id)
        else:
            q += " AND repo=?"
            a.append(repo)
        if not con.execute(q, a).fetchone()[0]:
            autopilot_stop(con, "plan đã xong hết task", run_id=r["id"], actor="hook", session_id=session_id)
        return None
    with tx(con):
        con.execute("UPDATE autoruns SET last_block_at=? WHERE id=?", (ts, r["id"]))
    scope = f"P{plan_id}" if plan_id else f"project {repo}"
    allow = f" Được phép làm không cần hỏi: {r['allow']}." if r["allow"] else ""
    return (f"[agent_tasks] Chế độ CHẠY LIÊN TỤC đang bật ({scope}, R{r['id']}) và còn task sẵn sàng: "
            + "; ".join(f"{t['id']} {t['title']}" for t in nxt)
            + ". Làm tiếp ngay: task_start → làm → task_finish, không dừng để hỏi giữa các task." + allow
            + " Chỉ dừng nếu thật sự cần người (xác nhận hành động khó đảo ngược/ra bên ngoài ngoài phạm vi được phép, "
              "quyết định của user, đăng nhập/thao tác tay) — khi đó: task_finish(blocked, why, action) hoặc "
              "autopilot(action='stop', reason) rồi mới dừng. User vừa hỏi việc khác ⇒ trả lời rồi dừng bình thường.")


def autopilot_brief(con, session_id) -> str | None:
    rows = _active_runs(con, session_id=session_id)
    if not rows:
        return None
    r = rows[0]
    scope = f"P{r['plan_id']}" if r["plan_id"] else f"project {r['repo']}"
    return (f"[agent_tasks] Phiên này đang CHẠY LIÊN TỤC {scope} (R{r['id']})"
            + (f", được phép: {r['allow']}" if r["allow"] else "")
            + ". Làm hết task agent sẵn sàng, chỉ dừng ở điểm cần người (autopilot(action='stop') khi dừng hẳn).")


def autopilot_end_session(con, session_id):
    if _active_runs(con, session_id=session_id):
        autopilot_stop(con, "phiên Claude kết thúc", actor="hook", session_id=session_id)


def list_sessions(con, hours=24) -> list[dict]:
    out = []
    for s in con.execute("SELECT * FROM sessions WHERE last_seen>? ORDER BY last_seen DESC", (now() - hours * 3600,)):
        ts_ = [f"T{r['id']}" for r in session_tasks(con, s["session_id"])]
        sid = s["session_id"]
        out.append(dict(session=("-".join(sid.split("-")[:2]) if sid.startswith("mcp-") else sid[:8]), repo=s["repo"], cwd=s["cwd"],
                        status=s["status"], client=s["client"] or "claude",
                        last_seen=fmt_ts(s["last_seen"]), tasks=ts_))
    return out


# ───────────────────────── tổng quan (dashboard) ─────────────────────────

def _classify(con, r) -> str:
    """Trạng thái hiển thị: done | in_progress | ready | waiting | paused | blocked | failed | cancelled."""
    st = r["status"]
    if st in ("todo", "paused"):
        ok, _ = _deps_done(con, r["id"])
        if not ok:
            return "waiting"
        return "ready" if st == "todo" else "paused"
    return st


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d")


def overview(con, plan_id=None, days=14, project=None) -> dict:
    """Số liệu tổng quan: KPI, năng suất theo ngày, burn-up, phân bổ theo plan/project, task chạy lâu.
    project = repo của plan (plan không repo → "-"): chỉ tính các plan đang mở của project đó."""
    q = ("SELECT t.*, p.title AS plan_title, p.status AS plan_status FROM tasks t JOIN plans p ON p.id=t.plan_id "
         "WHERE t.id NOT IN (SELECT DISTINCT parent_id FROM tasks WHERE parent_id IS NOT NULL)")
    a: list = []
    if plan_id:
        q += " AND t.plan_id=?"
        a.append(pid(plan_id))
    else:
        q += " AND p.status='active'"
        if project:
            q += " AND COALESCE(p.repo,'-')=?"
            a.append(project)
    rows = con.execute(q, a).fetchall()
    ts_now = now()
    today = _day(ts_now)
    stale = load_config()["stale_minutes"] * 60
    cls = {r["id"]: _classify(con, r) for r in rows}
    live = [r for r in rows if cls[r["id"]] != "cancelled"]

    def counts(rs):
        c: dict[str, int] = {}
        for r in rs:
            c[cls[r["id"]]] = c.get(cls[r["id"]], 0) + 1
        return c

    total = len(live)
    c_all = counts(live)
    cycle = sorted((r["finished_at"] - r["started_at"]) / 3600 for r in live
                   if r["status"] == "done" and r["started_at"] and r["finished_at"])

    def pct(xs, p):
        return round(xs[min(len(xs) - 1, int(p * len(xs)))], 1) if xs else None

    kpi = {
        "total": total, "done": c_all.get("done", 0),
        "pct_done": round(100 * c_all.get("done", 0) / total) if total else 0,
        "in_progress": c_all.get("in_progress", 0), "ready": c_all.get("ready", 0),
        "waiting": c_all.get("waiting", 0),
        "blocked_failed": c_all.get("blocked", 0) + c_all.get("failed", 0), "paused": c_all.get("paused", 0),
        "stale": sum(1 for r in live if _silent_stale(r, stale, ts_now)),
        "overdue": sum(1 for r in live if _due_state(_eff_due(con, r)[0], r["status"]) == "overdue"),
        "due_soon": sum(1 for r in live if _due_state(_eff_due(con, r)[0], r["status"]) == "soon"),
        "done_today": sum(1 for r in live if r["status"] == "done" and r["finished_at"]
                          and _day(r["finished_at"]) == today),
        "cycle_median_h": pct(cycle, 0.5), "cycle_p90_h": pct(cycle, 0.9),
    }

    ids = [r["id"] for r in rows]
    ev = con.execute(f"SELECT task_id, kind, ts FROM events WHERE kind IN ('done','started') AND ts>? "
                     f"AND task_id IN ({','.join('?' * len(ids)) or 'NULL'})",
                     (ts_now - days * 86400, *ids)).fetchall()
    day_list = [_day(ts_now - i * 86400) for i in range(days - 1, -1, -1)]
    thr = {d: {"done": set(), "started": set()} for d in day_list}
    for e in ev:
        d = _day(e["ts"])
        if d in thr:
            thr[d][e["kind"]].add(e["task_id"])
    throughput = [{"day": d, "done": len(thr[d]["done"]), "started": len(thr[d]["started"])} for d in day_list]

    burn = []
    for i in range(days * 2 - 1, -1, -1):
        end = datetime.fromtimestamp(ts_now - i * 86400, TZ).replace(hour=23, minute=59, second=59).timestamp()
        burn.append({"day": _day(end),
                     "scope": sum(1 for r in live if (r["created_at"] or 0) <= end),
                     "done": sum(1 for r in live if r["status"] == "done" and (r["finished_at"] or 9e12) <= end)})
    while len(burn) > 7 and burn[0]["scope"] == 0:  # bỏ đoạn đầu chưa có task
        burn.pop(0)

    by_plan: dict = {}
    by_repo: dict = {}
    for r in live:
        k = f"P{r['plan_id']}"
        by_plan.setdefault(k, {"id": k, "title": r["plan_title"], "rows": []})["rows"].append(r)
        by_repo.setdefault(r["repo"] or "-", []).append(r)
    plans = [{"id": v["id"], "title": v["title"], "counts": counts(v["rows"]), "total": len(v["rows"])}
             for v in by_plan.values()]
    repos = [{"id": k, "title": k, "counts": counts(v), "total": len(v)} for k, v in by_repo.items()]

    running = sorted((r for r in live if r["status"] == "in_progress"), key=lambda r: r["started_at"] or ts_now)
    longest = [{"id": f"T{r['id']}", "title": r["title"], "owner": r["owner"], "progress": r["progress"],
                "assignee": r["assignee"] or "agent",
                "hours": round((ts_now - (r["started_at"] or ts_now)) / 3600, 1),
                "silent_min": round((ts_now - (r["last_event_at"] or ts_now)) / 60)} for r in running[:8]]
    owners: dict[str, int] = {}
    for r in running:
        owners[r["owner"] or "-"] = owners.get(r["owner"] or "-", 0) + 1

    return {"kpi": kpi, "status_counts": c_all, "throughput": throughput, "burnup": burn,
            "by_plan": sorted(plans, key=lambda x: x["id"]), "by_repo": sorted(repos, key=lambda x: -x["total"]),
            "longest_running": longest, "owners": owners,
            "attention": _overview_attention(con, plan_id, project)}


def _overview_attention(con, plan_id, project) -> list[dict]:
    att = report(con, plan_id)["attention"]
    if plan_id or not project:
        return att
    pids = {f"P{r[0]}" for r in con.execute(
        "SELECT id FROM plans WHERE status='active' AND COALESCE(repo,'-')=?", (project,))}
    return [x for x in att if x.get("plan") in pids]
