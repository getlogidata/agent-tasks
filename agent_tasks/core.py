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
# task blocked đang chờ gì: bên ngoài (khách/đối tác/bên thứ ba) · Người trong nhóm · kẹt kỹ thuật.
# (Khác `waiting_on` trong task_dict = danh sách phụ thuộc chưa xong.)
BLOCKED_ON = ("external", "human", "tech")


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
           "review_stale_days": 7, "review_after_days": 7, "context_hint": True, "context_hint_soft": 150_000,
           "context_hint_hard": 200_000, "context_hint_idle": 100_000, "dashboard_port": 8765, "db": str(DATA_DIR / "tasks.db")}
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
  status TEXT NOT NULL DEFAULT 'active', created_at REAL, updated_at REAL, context TEXT, docs TEXT DEFAULT '[]',
  reviewed_at REAL, superseded_by INTEGER);
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY, plan_id INTEGER REFERENCES plans(id), parent_id INTEGER REFERENCES tasks(id),
  key TEXT, title TEXT NOT NULL, description TEXT, acceptance TEXT, repo TEXT,
  scope TEXT DEFAULT '[]', priority INTEGER DEFAULT 2, status TEXT NOT NULL DEFAULT 'todo',
  progress INTEGER DEFAULT 0, owner TEXT, session_id TEXT, blocked_reason TEXT,
  summary TEXT, outputs TEXT DEFAULT '[]', assignee TEXT DEFAULT 'agent', docs TEXT DEFAULT '[]', due_at REAL, start_at REAL,
  blocked_on TEXT, follow_up_at REAL, wake_at REAL,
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


def parse_when(v) -> float | None:
    """Mốc hẹn (wake / follow_up): '+2d' | '+12h' | '+30m' tính từ bây giờ, hoặc như parse_start (chỉ ngày → 00:00).
    '' / 'none' → None (xoá hẹn)."""
    if isinstance(v, str):
        m = re.fullmatch(r"\+\s*(\d+(?:\.\d+)?)\s*([dhm])", v.strip().lower())
        if m:
            return now() + float(m.group(1)) * {"d": 86400, "h": 3600, "m": 60}[m.group(2)]
    return parse_due(v, start=True)


def _norm_blocked_on(v) -> str | None:
    s = str(v or "").strip().lower()
    if s in ("", "none", "null", "clear"):
        return None
    s = {"ext": "external", "bên ngoài": "external", "khách": "external", "người": "human", "nguoi": "human",
         "kỹ thuật": "tech", "ky thuat": "tech", "technical": "tech"}.get(s, s)
    if s not in BLOCKED_ON:
        raise TaskError(f"blocked_on phải là {' | '.join(BLOCKED_ON)}, nhận {v!r}")
    return s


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
                     ("start_at", "REAL"), ("blocked_on", "TEXT"), ("follow_up_at", "REAL"),
                     ("wake_at", "REAL")):  # nâng cấp DB cũ
        if col not in cols:
            try:
                con.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError:  # phiên khác vừa thêm cùng lúc
                pass
    pcols = {r[1] for r in con.execute("PRAGMA table_info(plans)")}
    for col, ddl in (("context", "TEXT"), ("docs", "TEXT DEFAULT '[]'"), ("due_at", "REAL"), ("reviewed_at", "REAL"),
                     ("superseded_by", "INTEGER")):  # nâng cấp DB cũ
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
    if "hint_ctx" not in {r[1] for r in con.execute("PRAGMA table_info(sessions)")}:
        try:  # context (token) ở lần nhắc dọn context gần nhất của phiên
            con.execute("ALTER TABLE sessions ADD COLUMN hint_ctx INTEGER")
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


def task_dict(con, r: sqlite3.Row, detail=False, events=30) -> dict:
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
    d["blocked_on"] = r["blocked_on"]  # external | human | tech (chỉ có nghĩa khi blocked)
    d["follow_up"] = fmt_ts(r["follow_up_at"])  # ngày nhắc lại bên được chờ
    d["wake"] = fmt_ts(r["wake_at"])  # hẹn giờ tự về hàng chờ (việc theo dõi/xác minh)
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
                       for e in con.execute("SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT ?",
                                            (r["id"], events))]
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
    assignee, docs (thay toàn bộ), add_docs, due ('' = xoá hạn), start ('' = xoá), add_depends_on, remove_depends_on,
    blocked_on (external|human|tech), follow_up / wake ('+2d' | ngày giờ; '' = xoá)."""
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
        if f.get("blocked_on") is not None:
            sets.append("blocked_on=?")
            vals.append(_norm_blocked_on(f["blocked_on"]))
        if f.get("follow_up") is not None:
            sets.append("follow_up_at=?")
            vals.append(parse_when(f["follow_up"]))
        if f.get("wake") is not None:
            sets.append("wake_at=?")
            vals.append(parse_when(f["wake"]))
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
                    "started_at=COALESCE(started_at,?), finished_at=NULL, blocked_reason=NULL, updated_at=?, "
                    "blocked_on=NULL, follow_up_at=NULL, wake_at=NULL WHERE id=?", (actor, session_id, ts, ts, task_id))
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
                why=None, action=None, blocked_on=None, follow_up=None, wake=None) -> dict:
    """Kết thúc lượt làm: done | failed | blocked | paused.
    why/action (khi blocked/failed/paused): lý do + việc người điều phối cần làm/chốt → hiện ở mục Cần chú ý.
    blocked_on (khi blocked): external (chờ khách/bên ngoài) | human | tech. follow_up: ngày nhắc lại bên được chờ —
    trước ngày đó mục Cần chú ý không nhắc. wake (khi paused/blocked): hẹn giờ tự về hàng chờ — cho việc theo dõi /
    xác minh sau N giờ/ngày, thay vì paused vô thời hạn. Nhận '+2d' | '+12h' | 'YYYY-MM-DD [HH:MM]'."""
    task_id = tid(task_id)
    if status not in ("done", "failed", "blocked", "paused"):
        raise TaskError("status phải là done | failed | blocked | paused")
    if not summary or len(summary.strip()) < 5:
        raise TaskError("summary bắt buộc: kết quả / lý do / bước tiếp theo")
    b_on = _norm_blocked_on(blocked_on) if status == "blocked" else None
    fu = parse_when(follow_up) if status == "blocked" and follow_up is not None else None
    wk = parse_when(wake) if status in ("blocked", "paused") and wake is not None else None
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
        con.execute("UPDATE tasks SET blocked_on=?, follow_up_at=?, wake_at=? WHERE id=?", (b_on, fu, wk, task_id))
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
        if status not in ("blocked", "paused"):
            con.execute("UPDATE tasks SET wake_at=NULL WHERE id=?", (task_id,))
        if status != "blocked":
            con.execute("UPDATE tasks SET blocked_on=NULL, follow_up_at=NULL WHERE id=?", (task_id,))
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


def get_task(con, task_id, events=30) -> dict:
    return task_dict(con, _task_row(con, tid(task_id)), detail=True, events=max(0, events))


GET_TASKS_MAX = 10  # ~2.750 ký tự/task (p99 ~7.300): 10 task vẫn dưới trần 25k token kết quả MCP của Claude Code


def get_tasks(con, task_ids, events=5) -> dict:
    """Chi tiết nhiều task, giữ thứ tự, bỏ mã trùng. Mã sai → errors, không làm hỏng các task còn lại.
    Quá GET_TASKS_MAX → phần dư nằm ở remaining để gọi tiếp."""
    ids, errors = [], []
    for v in task_ids:
        try:
            i = tid(v)
        except TaskError as e:
            errors.append({"task_id": str(v), "error": str(e)})
            continue
        if i not in ids:
            ids.append(i)
    tasks = []
    for i in ids[:GET_TASKS_MAX]:
        try:
            tasks.append(get_task(con, i, events))
        except TaskError as e:
            errors.append({"task_id": f"T{i}", "error": str(e)})
    return {"tasks": tasks, "errors": errors, "remaining": [f"T{i}" for i in ids[GET_TASKS_MAX:]]}


# ───────────────────────── thao tác cấu trúc (replan) ─────────────────────────

def _not_running(r, what):
    if r["status"] == "in_progress":
        raise TaskError(f"T{r['id']} đang do '{r['owner']}' làm — task_finish/paused trước khi {what}")


def split_task(con, task_id, parts, downstream_to=None, reason=None, actor=None) -> dict:
    """Chia task thành các phần (task con). Task gốc thành task cha (giữ phụ thuộc của nó — task con kế thừa).
    parts: [{key?, title, description?, acceptance?, scope?, priority?, assignee?, due?, start?, depends_on?
    [key phần khác | "T<id>"], blocked_reason? (phần đang chờ → tạo sẵn blocked), blocked_on?, follow_up?, wake?}];
    mặc định kế thừa scope/priority/assignee/repo của task gốc.
    downstream_to = key / số thứ tự (0..) / "last" của phần mà task phía sau thật sự cần → task đang phụ thuộc task gốc
    chuyển sang phụ thuộc phần đó (không còn chờ cả task gốc). Bỏ trống = task phía sau vẫn chờ mọi phần xong."""
    task_id = tid(task_id)
    if not isinstance(parts, list) or len(parts) < 2:
        raise TaskError("parts phải có ≥ 2 phần")
    with tx(con):
        r = _task_row(con, task_id)
        _not_running(r, "chia")
        if r["status"] in CLOSED:
            raise TaskError(f"T{task_id} đã {r['status']} — không chia task đã đóng")
        if _children(con, task_id):
            raise TaskError(f"T{task_id} đã có task con — thêm phần bằng task_add(parent=T{task_id})")
        base = {"scope": json.loads(r["scope"] or "[]"), "priority": r["priority"], "assignee": r["assignee"],
                "repo": r["repo"]}
        extra = ("blocked_reason", "blocked_on", "follow_up", "wake")
        rows = []
        for i, pt in enumerate(parts):
            if not isinstance(pt, dict) or not pt.get("title"):
                raise TaskError(f"parts[{i}] thiếu title")
            rows.append({**base, **{k: v for k, v in pt.items() if k not in extra}, "parent": f"T{task_id}"})
        keymap = _insert_tasks(con, r["plan_id"], rows, r["repo"], actor)
        ids = [keymap[pt.get("key") or f"#{i}"] for i, pt in enumerate(parts)]
        for i, pt in enumerate(parts):
            if pt.get("blocked_reason"):
                con.execute("UPDATE tasks SET status='blocked', blocked_reason=?, blocked_on=?, follow_up_at=?, "
                            "wake_at=? WHERE id=?",
                            (pt["blocked_reason"], _norm_blocked_on(pt.get("blocked_on")),
                             parse_when(pt["follow_up"]) if pt.get("follow_up") else None,
                             parse_when(pt["wake"]) if pt.get("wake") else None, ids[i]))
        moved = []
        if downstream_to is not None:
            if downstream_to == "last":
                tgt = ids[-1]
            elif isinstance(downstream_to, int) or str(downstream_to).isdigit():
                k = int(downstream_to)
                if not 0 <= k < len(ids):
                    raise TaskError(f"downstream_to={downstream_to} ngoài khoảng 0..{len(ids) - 1}")
                tgt = ids[k]
            elif downstream_to in keymap:
                tgt = keymap[downstream_to]
            else:
                raise TaskError(f"downstream_to={downstream_to!r} không phải key/số thứ tự của phần nào")
            for (d,) in con.execute("SELECT task_id FROM deps WHERE depends_on=?", (task_id,)).fetchall():
                con.execute("DELETE FROM deps WHERE task_id=? AND depends_on=?", (d, task_id))
                _add_dep(con, d, tgt)
                moved.append(f"T{d}")
        # task gốc thành task cha: bỏ trạng thái chờ của chính nó, để tổng hợp từ task con
        con.execute("UPDATE tasks SET status='todo', owner=NULL, blocked_reason=NULL, blocked_on=NULL, "
                    "follow_up_at=NULL, wake_at=NULL, updated_at=? WHERE id=?", (now(), task_id))
        _autoresolve(con, task_id, "todo", actor)
        _event(con, task_id, r["plan_id"], "split",
               f"chia thành {', '.join(f'T{x}' for x in ids)}" + (f"; task phía sau {', '.join(moved)} → T{tgt}"
                                                                   if moved else "") + (f": {reason}" if reason else ""),
               actor=actor, data={"parts": [f"T{x}" for x in ids], "downstream": moved})
        _rollup_parent(con, task_id, actor)
        _rollup_parent(con, r["parent_id"], actor)
    return {"parts": {k: f"T{v}" for k, v in keymap.items()}, "downstream_moved": moved}


def merge_task(con, task_id, into, reason=None, actor=None) -> dict:
    """Gộp task_id vào task `into` (trùng việc): phụ thuộc của nó và task đang chờ nó chuyển sang `into`
    (bỏ cạnh tạo vòng / tự phụ thuộc), rồi task_id → cancelled 'gộp vào T..'. Chỉ gộp task lá."""
    task_id, into = tid(task_id), tid(into)
    if task_id == into:
        raise TaskError("không gộp task vào chính nó")
    with tx(con):
        r, t = _task_row(con, task_id), _task_row(con, into)
        _not_running(r, "gộp")
        if _children(con, task_id):
            raise TaskError(f"T{task_id} có task con — chỉ gộp task lá (gộp từng task con, hoặc move)")
        if t["status"] in CLOSED:
            raise TaskError(f"T{into} đã {t['status']} — gộp vào task còn mở")
        skipped = []
        for (d,) in con.execute("SELECT depends_on FROM deps WHERE task_id=?", (task_id,)).fetchall():
            if d != into and not _would_cycle(con, into, d):
                con.execute("INSERT OR IGNORE INTO deps VALUES(?,?)", (into, d))
            elif d != into:
                skipped.append(f"T{into}→T{d}")
        for (w,) in con.execute("SELECT task_id FROM deps WHERE depends_on=?", (task_id,)).fetchall():
            con.execute("DELETE FROM deps WHERE task_id=? AND depends_on=?", (w, task_id))
            if w != into and not _would_cycle(con, w, into):
                con.execute("INSERT OR IGNORE INTO deps VALUES(?,?)", (w, into))
            elif w != into:
                skipped.append(f"T{w}→T{into}")
        con.execute("DELETE FROM deps WHERE task_id=?", (task_id,))
        msg = f"gộp vào T{into}" + (f": {reason}" if reason else "")
        con.execute("UPDATE tasks SET status='cancelled', owner=NULL, summary=?, blocked_reason=NULL, blocked_on=NULL, "
                    "follow_up_at=NULL, wake_at=NULL, finished_at=?, updated_at=? WHERE id=?",
                    (msg, now(), now(), task_id))
        _event(con, task_id, r["plan_id"], "merged", msg, actor=actor, data={"into": f"T{into}"})
        _event(con, into, t["plan_id"], "note", f"nhận gộp từ T{task_id} {r['title']}"
               + (f" (acceptance: {_short(r['acceptance'], 200)})" if r["acceptance"] else ""), actor=actor)
        _autoresolve(con, task_id, "cancelled", actor)
        _rollup_parent(con, r["parent_id"], actor)
    return {"into": f"T{into}", "skipped_cycle": skipped}


def move_task(con, task_id, plan_id, parent=None, reason=None, actor=None) -> dict:
    """Chuyển task (cùng mọi task con) sang plan khác; giữ phụ thuộc (thành phụ thuộc liên plan).
    parent = task cha mới trong plan đích (bỏ trống = gốc). Project theo plan đích nếu task đang theo plan cũ."""
    task_id, dst = tid(task_id), pid(plan_id)
    with tx(con):
        r = _task_row(con, task_id)
        if r["plan_id"] == dst and parent is None:
            return {"plan": f"P{dst}", "moved": []}
        src = _plan_row(con, r["plan_id"]) if r["plan_id"] else None
        dp = _plan_row(con, dst)
        new_parent = tid(parent) if parent else None
        if new_parent:
            pr = _task_row(con, new_parent)
            if pr["plan_id"] != dst:
                raise TaskError(f"T{new_parent} không thuộc P{dst}")
            if new_parent == task_id or new_parent in _descendants(con, task_id):
                raise TaskError("task cha mới không được là chính nó / task con của nó")
        ids = [task_id] + _descendants(con, task_id)
        for i in ids:
            x = _task_row(con, i)
            if x["status"] == "in_progress":
                raise TaskError(f"T{i} đang do '{x['owner']}' làm — chuyển sau khi xong/paused")
        for i in ids:
            x = _task_row(con, i)
            repo = dp["repo"] if (src and x["repo"] == src["repo"]) else x["repo"]
            con.execute("UPDATE tasks SET plan_id=?, repo=?, updated_at=? WHERE id=?", (dst, repo, now(), i))
        con.execute("UPDATE tasks SET parent_id=? WHERE id=?", (new_parent, task_id))
        msg = f"chuyển P{r['plan_id']} → P{dst}" + (f" (cha T{new_parent})" if new_parent else "") \
            + (f": {reason}" if reason else "")
        _event(con, task_id, dst, "moved", msg, actor=actor, data={"from": f"P{r['plan_id']}", "tasks": len(ids)})
        if src:
            _event(con, None, src["id"], "moved", f"T{task_id} {r['title']}: {msg}", actor=actor)
        _rollup_parent(con, r["parent_id"], actor)
        _rollup_parent(con, new_parent, actor)
    return {"plan": f"P{dst}", "moved": [f"T{i}" for i in ids]}


def supersede_plan(con, plan_id, by, move_open=False, reason=None, actor=None) -> dict:
    """Plan cũ bị plan `by` thay hướng: task còn mở được chuyển sang `by` (move_open=true: tất cả; danh sách
    ["T12",…]: chỉ những task đó, còn lại huỷ) hoặc huỷ; ghi superseded_by + đóng plan cũ."""
    old, new = pid(plan_id), pid(by)
    if old == new:
        raise TaskError("plan không thể thay chính nó")
    with tx(con):
        po, pn = _plan_row(con, old), _plan_row(con, new)
        rows = con.execute("SELECT * FROM tasks WHERE plan_id=? AND status NOT IN ('done','cancelled')",
                           (old,)).fetchall()
        busy = [f"T{x['id']}" for x in rows if x["status"] == "in_progress"]
        if busy:
            raise TaskError(f"P{old} còn task đang chạy: {', '.join(busy)} — kết thúc trước khi supersede")
        open_ids = {x["id"] for x in rows}
        if move_open is True:
            keep = {x["id"] for x in rows if x["parent_id"] not in open_ids}  # task gốc mở; con đi theo cha
        elif isinstance(move_open, list):
            keep = {tid(x) for x in move_open}
            bad = keep - open_ids
            if bad:
                raise TaskError(f"không phải task mở của P{old}: {', '.join(f'T{x}' for x in sorted(bad))}")
        else:
            keep = set()
        moved: list[str] = []
        for i in sorted(keep):
            if _task_row(con, i)["plan_id"] == old:
                moved += move_task(con, i, new, reason=f"P{old} được thay bởi P{new}", actor=actor)["moved"]
        cancelled = []
        why = f"plan P{old} được thay bởi P{new}" + (f": {reason}" if reason else "")
        for x in con.execute("SELECT * FROM tasks WHERE plan_id=? AND status NOT IN ('done','cancelled') "
                             "ORDER BY id DESC", (old,)).fetchall():
            con.execute("UPDATE tasks SET status='cancelled', owner=NULL, summary=COALESCE(summary,?), "
                        "blocked_on=NULL, follow_up_at=NULL, wake_at=NULL, finished_at=?, updated_at=? WHERE id=?",
                        (why, now(), now(), x["id"]))
            _event(con, x["id"], old, "status", f"{x['status']} → cancelled: {why}", actor=actor)
            _autoresolve(con, x["id"], "cancelled", actor)
            cancelled.append(f"T{x['id']}")
        con.execute("UPDATE plans SET status='closed', superseded_by=?, updated_at=? WHERE id=?", (new, now(), old))
        _event(con, None, old, "superseded", why, actor=actor,
               data={"by": f"P{new}", "moved": moved, "cancelled": cancelled})
        _event(con, None, new, "plan_edited", f"nhận {len(moved)} task từ P{old} {po['title']} (supersede)",
               actor=actor)
    return {"plan": f"P{old}", "superseded_by": f"P{new}", "moved": moved, "cancelled": cancelled,
            "new_title": pn["title"]}


# ───────────────────────── batch ─────────────────────────

_UPDATE_FIELDS = ("title", "description", "acceptance", "priority", "scope", "parent", "add_depends_on",
                  "remove_depends_on", "assignee", "docs", "add_docs", "due", "start", "blocked_on", "follow_up",
                  "wake")
_BATCH_OPS = {  # op -> trường được phép (ngoài op/task_id/task_ids/agent)
    "update": _UPDATE_FIELDS,
    "set_status": ("status", "reason"),
    "finish": ("status", "summary", "outputs", "why", "action", "blocked_on", "follow_up", "wake"),
    "progress": ("message", "percent", "milestone"),
    "note": ("message",),
    "start": ("force",),
    "split": ("parts", "downstream_to", "reason"),
    "merge": ("into", "reason"),
    "move": ("plan_id", "parent", "reason"),
    "supersede": ("plan_id", "by", "move_open", "reason"),  # cấp plan: không cần task_id
}
_PLAN_OPS = ("supersede",)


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
                        session_id, o.get("why"), o.get("action"), o.get("blocked_on"), o.get("follow_up"),
                        o.get("wake"))
        return {"status": o.get("status"), "unlocked": r["unlocked"]}
    if op == "progress":
        progress_task(con, task_id, o.get("message"), o.get("percent"), bool(o.get("milestone")), o.get("agent"),
                      session_id)
        return {}
    if op == "note":
        note(con, task_id, o.get("message"), a)
        return {}
    if op == "split":
        return split_task(con, task_id, o.get("parts"), o.get("downstream_to"), o.get("reason"), a)
    if op == "merge":
        if not o.get("into"):
            raise TaskError("merge cần into")
        return merge_task(con, task_id, o["into"], o.get("reason"), a)
    if op == "move":
        if not o.get("plan_id"):
            raise TaskError("move cần plan_id (plan đích)")
        return move_task(con, task_id, o["plan_id"], o.get("parent"), o.get("reason"), a)
    if op == "supersede":
        if not o.get("plan_id") or not o.get("by"):
            raise TaskError("supersede cần plan_id (plan cũ) và by (plan mới)")
        return supersede_plan(con, o["plan_id"], o["by"], o.get("move_open") or False, o.get("reason"), a)
    r = start_task(con, task_id, a, session_id, bool(o.get("force")))  # op == "start"
    return {"status": r["task"]["status"]}


def _snap(con, plan_ids) -> dict[int, dict]:
    """Ảnh chụp gọn các task của những plan (để so trước/sau một lượt replan)."""
    out = {}
    if not plan_ids:
        return out
    q = f"SELECT * FROM tasks WHERE plan_id IN ({','.join('?' * len(plan_ids))})"
    for r in con.execute(q, list(plan_ids)):
        out[r["id"]] = {"title": r["title"], "status": r["status"], "plan": f"P{r['plan_id']}",
                        "parent": f"T{r['parent_id']}" if r["parent_id"] else None, "priority": r["priority"],
                        "deps": [f"T{x}" for x in sorted(_deps(con, r["id"]))], "due": fmt_due(r["due_at"]),
                        "assignee": r["assignee"], "blocked_on": r["blocked_on"],
                        "follow_up": fmt_ts(r["follow_up_at"]), "wake": fmt_ts(r["wake_at"])}
    return out


def _replan_plans(con, replan, steps) -> set[int]:
    ps = {pid(replan["plan_id"])}
    for _i, op, t, o in steps:
        if t:
            r = con.execute("SELECT plan_id FROM tasks WHERE id=?", (tid(t),)).fetchone()
            if r and r[0]:
                ps.add(r[0])
        for k in ("plan_id", "by"):
            if op in ("move", "supersede") and o.get(k):
                ps.add(pid(o[k]))
    return ps


def review_hint(con, repo=None, max_plans=3) -> str | None:
    """Một dòng nhắc rà soát cho đầu phiên / task_next: plan active quá review_after_days chưa rà soát (tính từ
    reviewed_at, không có thì từ lúc tạo), ưu tiên plan có task kẹt; plan đã hết task mà chưa đóng. None = không nhắc."""
    cfg = load_config()
    after, stale = float(cfg.get("review_after_days", 7)) * 86400, float(cfg.get("review_stale_days", 7)) * 86400
    if after <= 0:
        return None
    ts = now()
    q, a = "SELECT * FROM plans WHERE status='active'", []
    if repo:
        q += " AND repo=?"
        a.append(repo)
    due, empty = [], []
    for p in con.execute(q, a).fetchall():
        leaves = con.execute(f"SELECT * FROM tasks WHERE plan_id=? AND {_leaf_ids_sql()}", (p["id"],)).fetchall()
        open_l = [r for r in leaves if r["status"] not in CLOSED]
        if leaves and not open_l:
            empty.append(f"P{p['id']}")
            continue
        ref = p["reviewed_at"] or p["created_at"] or ts
        if not open_l or ts - ref <= after:
            continue
        stuck = sum(1 for r in open_l if r["status"] in ("blocked", "paused", "failed")
                    and not any(r[c] and r[c] > ts for c in ("wake_at", "follow_up_at"))
                    and ts - (r["last_event_at"] or r["updated_at"] or ts) > stale)
        due.append((stuck, ts - ref, p["id"]))
    if not due and not empty:
        return None
    due.sort(reverse=True)
    parts = []
    for stuck, age, i in due[:max_plans]:
        parts.append(f"P{i} (chưa rà soát {round(age / 86400)} ngày" + (f", {stuck} task kẹt" if stuck else "") + ")")
    msg = "[agent_tasks] Nên replan: " + ", ".join(parts) + (f" và {len(due) - max_plans} plan khác" if len(due) > max_plans else "") \
        if parts else "[agent_tasks]"
    if empty:
        msg += ("." if parts else "") + f" {len(empty)} plan đã hết task nhưng chưa đóng ({', '.join(empty[:5])}" \
               + ("…" if len(empty) > 5 else "") + ")"
    return msg + ". Khi user muốn: plan_review → đề xuất → user chốt (không tự làm)."


def replan_history(con, plan_id, limit=20) -> list[dict]:
    """Các lượt replan / rà soát / supersede của plan (mới trước), kèm thay đổi trước/sau."""
    out = []
    for e in con.execute("SELECT * FROM events WHERE plan_id=? AND task_id IS NULL AND kind IN "
                         "('replan','reviewed','superseded') ORDER BY id DESC LIMIT ?", (pid(plan_id), limit)):
        d = json.loads(e["data"] or "{}")
        out.append({"ts": fmt_ts(e["ts"]), "kind": e["kind"], "actor": e["actor"], "message": e["message"],
                    "rationale": d.get("rationale"), "changes": d.get("changes") or [],
                    "by": d.get("by"), "moved": d.get("moved"), "cancelled": d.get("cancelled")})
    return out


def mark_reviewed(con, plan_id, actor=None, note_msg=None) -> dict:
    """Ghi nhận đã rà soát plan (không đổi gì) → reviewed_at = bây giờ; nhắc rà soát tính lại từ mốc này."""
    r = _plan_row(con, plan_id)
    with tx(con):
        con.execute("UPDATE plans SET reviewed_at=? WHERE id=?", (now(), r["id"]))
        _event(con, None, r["id"], "reviewed", note_msg or "đã rà soát plan", actor=actor)
    return {"ok": True, "plan": f"P{r['id']}", "reviewed": fmt_ts(now())}


def batch_tasks(con, ops, atomic=False, actor="main", session_id=None, replan=None) -> dict:
    """Nhiều thao tác trên nhiều task trong một lần gọi. ops: [{op, task_id | task_ids:[...], ...trường của op}].
    op: update | set_status | finish | progress | note | start (trường như tool đơn tương ứng)
    | split | merge | move (thao tác cấu trúc trên task) | supersede (cấp plan, không cần task_id).
    task_ids = áp cùng thao tác cho nhiều task. atomic=True: một lệnh lỗi → huỷ toàn bộ;
    False (mặc định): lệnh lỗi bị bỏ qua, các lệnh còn lại vẫn ghi, kết quả từng lệnh ở results.
    replan = {plan_id, rationale}: đây là một lượt replan đã được user chốt → ghi event 'replan' trên plan
    (lý do + thay đổi trước/sau của từng task) và đặt reviewed_at của plan."""
    if not isinstance(ops, list) or not ops:
        raise TaskError("ops phải là danh sách khác rỗng")
    if replan is not None:
        if not isinstance(replan, dict) or not replan.get("plan_id") or not (replan.get("rationale") or "").strip():
            raise TaskError("replan cần {plan_id, rationale} (lý do đã được user chốt)")
        _plan_row(con, replan["plan_id"])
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
        if op in _PLAN_OPS:
            steps.append((i, op, None, o))
            continue
        ids = o.get("task_ids") or ([o["task_id"]] if o.get("task_id") is not None else [])
        if isinstance(ids, (str, int)):
            ids = [ids]
        if not ids:
            raise TaskError(f"ops[{i}] ({op}) thiếu task_id/task_ids")
        steps += [(i, op, f"T{tid(t)}", o) for t in ids]

    results, unlocked = [], []
    rp_plans = _replan_plans(con, replan, steps) if replan else set()
    before = _snap(con, rp_plans) if replan else {}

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

    def log_replan():
        for x in results:  # plan đích của split/move/supersede có thể chưa nằm trong ảnh trước
            for k in ("plan", "superseded_by"):
                if x.get(k):
                    rp_plans.add(pid(x[k]))
        after = _snap(con, rp_plans)
        changes = []
        for i in sorted(set(before) | set(after)):
            b, a = before.get(i), after.get(i)
            if b != a:
                diff = {k: [(b or {}).get(k), (a or {}).get(k)] for k in (a or b) if (b or {}).get(k) != (a or {}).get(k)}
                changes.append({"task": f"T{i}", "title": (a or b)["title"], "new": b is None, "diff": diff})
        P = pid(replan["plan_id"])
        con.execute("UPDATE plans SET reviewed_at=? WHERE id=?", (now(), P))
        _event(con, None, P, "replan", f"replan: {_short(replan['rationale'], 300)} ({len(changes)} task thay đổi)",
               actor=actor, session_id=session_id,
               data={"rationale": replan["rationale"], "ops": len(steps), "changes": changes})
        return len(changes)

    n_changed = None
    if atomic or replan:
        with tx(con):
            run_all()
            if replan:
                n_changed = log_replan()
    else:
        run_all()
    failed = sum(1 for r in results if not r["ok"])
    out = {"ok": failed == 0, "applied": len(results) - failed, "failed": failed, "results": results}
    if n_changed is not None:
        out["replan"] = {"plan": f"P{pid(replan['plan_id'])}", "changed_tasks": n_changed}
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


def wake_due(con, actor="auto") -> list[str]:
    """Task paused/blocked có hẹn giờ (wake_at) đã tới → về todo (hàng chờ). Chạy lười mỗi lần đọc hàng chờ /
    Cần chú ý, không cần cron. Trả các task vừa được đánh thức."""
    rows = con.execute("SELECT id FROM tasks WHERE wake_at IS NOT NULL AND wake_at<=? AND status IN "
                       "('paused','blocked')", (now(),)).fetchall()
    out = []
    for (i,) in rows:
        try:
            with tx(con):
                r = _task_row(con, i)
                if r["status"] not in ("paused", "blocked") or not r["wake_at"] or r["wake_at"] > now():
                    continue
                con.execute("UPDATE tasks SET status='todo', owner=NULL, blocked_reason=NULL, blocked_on=NULL, "
                            "follow_up_at=NULL, wake_at=NULL, updated_at=? WHERE id=?", (now(), i))
                _event(con, i, r["plan_id"], "woke", f"tới giờ hẹn ({fmt_ts(r['wake_at'])}): {r['status']} → todo",
                       actor=actor)
                _autoresolve(con, i, "todo", actor)
                _rollup_parent(con, r["parent_id"], actor)
                out.append(f"T{i}")
        except sqlite3.OperationalError:  # DB đang bận / chỉ đọc: để lần đọc sau
            break
    return out


def ready_tasks(con, plan_id=None, limit=10, repo=None, include_human=False) -> dict:
    """Task lá sẵn sàng chạy: todo/paused, phụ thuộc xong, cha không bị chặn,
    scope không đụng task đang chạy. Chọn tham lam thành 1 'đợt song song' không đụng scope nhau.
    Mặc định bỏ task của Người (assignee=human) — agent không nhận; dashboard truyền include_human=True.
    Task paused còn hẹn giờ (wake_at chưa tới) và task của plan hoãn (on_hold) không nằm trong hàng chờ."""
    wake_due(con)
    q, a = ("SELECT * FROM tasks WHERE status IN ('todo','paused') AND (wake_at IS NULL OR wake_at<=?) "
            "AND COALESCE(plan_id,0) NOT IN (SELECT id FROM plans WHERE status='on_hold')"), [now()]  # plan hoãn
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
    # mặc định: plan đang mở + plan hoãn (on_hold — vẫn cần thấy để khỏi tạo trùng); include_closed: cả plan đã đóng
    q = "SELECT * FROM plans" + ("" if include_closed else " WHERE status<>'closed'") + " ORDER BY id DESC"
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
            "reviewed": fmt_ts(r["reviewed_at"]),
            "superseded_by": f"P{r['superseded_by']}" if r["superseded_by"] else None,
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
            "owners": owners, "repos": repos, "waves": waves(con, r["id"]),
            "replans": replan_history(con, r["id"], 5)}


PLAN_STATUSES = ("active", "on_hold", "closed")  # on_hold = hoãn: không vào hàng chờ, không bị nhắc rà soát


def set_plan_status(con, plan_id, status) -> dict:
    if status not in PLAN_STATUSES:
        raise TaskError(f"status plan phải là {' | '.join(PLAN_STATUSES)}")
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
    basis = r["last_event_at"] if t["kind"] == "stale" else r["follow_up_at"] if t["kind"] == "follow_up" \
        else (r["blocked_reason"] or r["summary"] or "")
    return f"{t['kind']}:{r['id']}:{zlib.crc32(str(basis).encode()):x}"


def attention_items(con, plan_id=None) -> list[dict]:
    """Danh sách cần chú ý, mỗi mục: what (cái gì) · why (tại sao) · action (cần làm gì).
    Nguồn: (1) mục do agent/người tạo (bảng alerts, còn mở); (2) mục tự sinh từ trạng thái task —
    blocked/failed/paused/im lặng, đến ngày nhắc lại (follow_up). Mục tự sinh tự biến mất khi trạng thái task đổi;
    ẩn tay bằng resolve_alert. Task có hẹn (follow_up_at / wake_at) chưa tới thì không nhắc."""
    wake_due(con)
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
        elif st in ("blocked", "paused") and r["wake_at"] and r["wake_at"] > ts_now:
            continue  # đã hẹn giờ tự về hàng chờ
        elif st == "blocked" and r["follow_up_at"] and r["follow_up_at"] > ts_now:
            continue  # đang chờ có hẹn ngày nhắc lại
        elif st == "blocked" and r["follow_up_at"]:
            kind = "follow_up"
            late = round((ts_now - r["follow_up_at"]) / 86400, 1)
            what = f"{tl} — đến ngày nhắc lại" + (f" (trễ {late} ngày)" if late >= 1 else "")
            why = _short(r["blocked_reason"]) or "Đang chờ bên ngoài trả lời."
            action = ("Nhắc lại bên được chờ. Có trả lời → 'Trả về hàng chờ'; chưa có → hẹn ngày nhắc tiếp "
                      "(task_update follow_up=+3d). Không cần nữa → 'Huỷ'.")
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
                    "blocked_on": r["blocked_on"], "follow_up": fmt_ts(r["follow_up_at"]),
                    "vars": {"title": r["title"], "owner": r["owner"], "hours": round(silent / 3600, 1),
                             "follow_up": fmt_ts(r["follow_up_at"]),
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
    order = {"custom": 0, "overdue": 1, "follow_up": 2, "failed": 3, "blocked": 4, "stale": 5, "paused": 6}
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


# ───────────────────────── replan: chẩn đoán plan đã chạy lâu ─────────────────────────
# Chỉ đọc, xác định, không gọi LLM. Agent dùng kết quả để đề xuất; user chốt; áp dụng bằng 1 task_batch.

REVIEW_ORDER = ("plan_empty", "stuck", "chain_blocked", "overdue", "overlap", "plan_dormant", "context_stale",
                "priority_drift", "split_candidate", "parent_open")
_WAIT_EXT = re.compile(r"chờ|đợi|khách|trả lời|xác nhận|phản hồi|duyệt|waiting|reply|confirm|approv", re.I)
_WATCH = re.compile(r"theo dõi|xác minh|kiểm tra lại|hôm sau|ngày sau|soak|monitor|verify|observe|watch", re.I)
_STOP = {"của", "cho", "theo", "trong", "với", "các", "những", "được", "không", "từng", "khi", "sau", "trước",
         "bằng", "qua", "vào", "lên", "mới", "the", "and", "for", "with", "from", "into", "plan", "task", "fix",
         "sửa", "thêm", "làm", "chạy", "bật", "đưa", "lỗi", "data", "dữ", "liệu", "khách", "người", "ngày",
         "hành", "vận", "báo", "cáo", "spec", "tháng", "google"}


def _specific(paths) -> list[str]:
    """Bỏ scope quá rộng (thư mục gốc 1 cấp như app/, portal/, docs/): chồng ở đó không nói lên trùng việc."""
    out = []
    for x in paths:
        segs = [s for s in x.rstrip("/*").replace("\\", "/").split("/") if s and s != ".."]
        if len(segs) >= 2:
            out.append(x)
    return out


def _leaf_ids_sql() -> str:
    return "id NOT IN (SELECT DISTINCT parent_id FROM tasks WHERE parent_id IS NOT NULL)"


def _descendants(con, task_id) -> list[int]:
    out, stack = [], [task_id]
    while stack:
        for (k,) in con.execute("SELECT id FROM tasks WHERE parent_id=?", (stack.pop(),)):
            out.append(k)
            stack.append(k)
    return out


def _downstream(con, task_id) -> list[int]:
    """Task chưa đóng phải chờ task_id (bắc cầu, cả liên plan): ai phụ thuộc vào nó hoặc vào tổ tiên của nó
    (task cha chỉ xong khi con xong), kèm task con của những task đó (con kế thừa phụ thuộc của cha)."""
    seen: set[int] = set()
    stack = [task_id]
    while stack:
        cur = stack.pop()
        srcs = [cur] + [a["id"] for a in _ancestors(con, cur)]
        for s in srcs:
            for (d,) in con.execute("SELECT task_id FROM deps WHERE depends_on=?", (s,)):
                for x in [d] + _descendants(con, d):
                    if x not in seen and x != task_id:
                        seen.add(x)
                        stack.append(x)
    if not seen:
        return []
    q = f"SELECT id FROM tasks WHERE id IN ({','.join('?' * len(seen))}) AND status NOT IN ('done','cancelled')"
    return sorted(r[0] for r in con.execute(q, list(seen)))


def _tokens(s: str, repo: str | None) -> set[str]:
    skip = set(re.findall(r"\w+", (repo or "").lower()))
    return {w for w in re.findall(r"\w+", (s or "").lower())
            if len(w) >= 4 and not w.isdigit() and w not in _STOP and w not in skip}


def _age_d(ts, ts_now) -> float:
    return round((ts_now - ts) / 86400, 1) if ts else 0.0


def _ack_ts(p, ts_now, after) -> float | None:
    """Mốc rà soát còn hiệu lực của plan (reviewed_at trong review_after_days), không thì None."""
    r = p["reviewed_at"]
    return r if r and ts_now - r <= after else None


def _quiet_since(con, plan_id, ts) -> bool:
    """Plan không có diễn biến mới (ngoài chính việc rà soát / replan) sau mốc ts."""
    return not con.execute("SELECT 1 FROM events WHERE plan_id=? AND ts>? AND kind NOT IN ('reviewed','replan') "
                           "LIMIT 1", (plan_id, ts)).fetchone()


def plan_review(con, plan_id=None, repo=None, stale_days=None, limit=60) -> dict:
    """Chẩn đoán để replan. Phạm vi: plan_id | repo (mọi plan active của project) | không truyền (mọi plan active).
    Mỗi finding: kind, plan, task?, what (cái gì), why (vì sao đáng xem), suggest (đề xuất xử lý), impact (số task
    chưa đóng phải chờ, tính cả liên plan). Sắp theo impact rồi theo loại."""
    cfg = load_config()
    sd = float(stale_days if stale_days is not None else cfg.get("review_stale_days", 7))
    ts_now, lim = now(), sd * 86400
    after = float(cfg.get("review_after_days", 7)) * 86400  # rà soát xong → ẩn dormant/overlap trong khoảng này
    if plan_id:
        plans = [_plan_row(con, plan_id)]
    else:
        q, a = "SELECT * FROM plans WHERE status='active'", []
        if repo:
            q += " AND repo=?"
            a.append(repo)
        plans = con.execute(q + " ORDER BY id", a).fetchall()
    pids = [p["id"] for p in plans]
    out: list[dict] = []

    def add(kind, p, what, why, suggest, task=None, impact=0, **extra):
        out.append({"kind": kind, "plan": f"P{p}", "task": f"T{task}" if task else None, "what": what, "why": why,
                    "suggest": suggest, "impact": impact, **extra})

    last_ev = {r[0]: r[1] for r in con.execute("SELECT plan_id, MAX(ts) FROM events WHERE plan_id IS NOT NULL "
                                               "GROUP BY plan_id")}
    open_scope: dict[int, list[str]] = {}
    for p in plans:
        P = p["id"]
        leaves = con.execute(f"SELECT * FROM tasks WHERE plan_id=? AND {_leaf_ids_sql()}", (P,)).fetchall()
        open_l = [r for r in leaves if r["status"] not in CLOSED]
        open_scope[P] = _specific(sorted({s for r in open_l for s in json.loads(r["scope"] or "[]")}))
        idle = _age_d(last_ev.get(P) or p["created_at"], ts_now)
        active = p["status"] == "active"
        if active and leaves and not open_l:
            add("plan_empty", P, f"P{P} {p['title']}: không còn task mở ({len(leaves)} task đã đóng)",
                f"Plan vẫn active nên còn chiếm chỗ trên dashboard và trong task_next/report; im {idle} ngày.",
                "Đóng plan (plan_update status=closed). Còn việc chưa ghi thì thêm task trước khi đóng.")
            continue
        elif active and open_l and ts_now - (last_ev.get(P) or p["created_at"]) > lim and not (
                _ack_ts(p, ts_now, after) and _quiet_since(con, P, p["reviewed_at"])):
            started = sum(1 for r in leaves if r["started_at"])
            add("plan_dormant", P, f"P{P} {p['title']}: im {idle} ngày, {len(open_l)}/{len(leaves)} task còn mở",
                f"Không có sự kiện nào quá {sd:g} ngày; {started}/{len(leaves)} task từng được bắt đầu.",
                "Hỏi user còn cần không: cần → đặt lại ưu tiên/hạn và cập nhật context; đã đổi hướng → supersede "
                "sang plan mới hoặc huỷ phần còn lại.", idle_days=idle)
        # bối cảnh cũ: plan khác cùng project, chồng scope, có hoạt động sau lần cuối context được sửa
        ctx_ts = max(p["updated_at"] or 0, p["reviewed_at"] or 0) or p["created_at"]
        if open_l and open_scope[P] and ts_now - ctx_ts > lim:
            newer = []
            for o in con.execute("SELECT * FROM plans WHERE repo IS ? AND id<>?", (p["repo"], P)).fetchall():
                osc = _specific({s for (sc,) in con.execute("SELECT scope FROM tasks WHERE plan_id=?", (o["id"],))
                                 for s in json.loads(sc or "[]")})
                if osc and _scope_overlap(open_scope[P], osc) and (last_ev.get(o["id"]) or 0) > ctx_ts:
                    newer.append(f"P{o['id']}")
            if newer:
                add("context_stale", P, f"P{P} {p['title']}: bối cảnh chưa sửa {_age_d(ctx_ts, ts_now)} ngày",
                    f"{', '.join(newer)} cùng project đã sửa vào cùng file/thư mục sau đó; giả định của plan có thể đã cũ.",
                    "Đọc lại source/docs + git log của các file trong scope, cập nhật context (plan_update) và sửa "
                    "task không còn đúng.", related=newer)
        # task lá chưa đóng
        for r in open_l:
            T, st = r["id"], r["status"]
            age = _age_d(r["last_event_at"] or r["updated_at"], ts_now)
            down = _downstream(con, T)
            scheduled = any(r[c] and r[c] > ts_now for c in ("wake_at", "follow_up_at"))  # đã hẹn → không kẹt
            stuck_here = not scheduled and st in ("blocked", "paused", "failed") and \
                ts_now - (r["last_event_at"] or r["updated_at"] or ts_now) > lim
            if stuck_here:
                reason = r["blocked_reason"] or r["summary"] or ""
                if st == "blocked" and _WAIT_EXT.search(f"{reason} {r['title']}"):
                    sug = ("Đang chờ bên ngoài: nhắc lại người được chờ rồi task_update(blocked_on='external', "
                           "follow_up='+3d'); tách phần làm được không cần câu trả lời thành task riêng để task phía "
                           "sau không kẹt theo.")
                elif _WATCH.search(f"{r['title']} {reason}"):
                    sug = ("Việc theo dõi/xác minh có hẹn giờ, không phải việc bỏ dở: kiểm ngay kết quả rồi đóng, "
                           "hoặc task_update(wake='+1d') để tự về hàng chờ đúng hẹn thay vì paused vô thời hạn.")
                elif st == "failed":
                    sug = "Chốt 1 hướng: thử lại, chia nhỏ phần lỗi, đổi cách làm, hoặc huỷ."
                else:
                    sug = "Chia task: tách phần làm được ngay khỏi phần đang kẹt; hoặc đổi hướng / huỷ nếu không còn cần."
                add("stuck", P, f"T{T} {r['title']}: {st} {age} ngày",
                    _short(reason) or "Không ghi lý do.", sug, task=T, impact=len(down),
                    assignee=r["assignee"] or "agent", chain=[f"T{x}" for x in down[:12]])
            elif st in ("blocked", "paused", "failed") and down:
                add("chain_blocked", P, f"T{T} {r['title']}: {st}, {len(down)} task phía sau kẹt theo",
                    _short(r["blocked_reason"] or r["summary"]) or "Không ghi lý do.",
                    "Gỡ sớm hoặc tách phần làm được để mở khoá task phía sau.", task=T, impact=len(down),
                    chain=[f"T{x}" for x in down[:12]])
            due, _src = _eff_due(con, r)
            if due is not None and due < ts_now:
                add("overdue", P, f"T{T} {r['title']}: quá hạn {_age_d(due, ts_now)} ngày (hạn {fmt_due(due)})",
                    f"Còn '{st}'; {len(down)} task phía sau trễ theo.",
                    "Làm/giao ngay, hoặc dời hạn nếu hạn cũ không còn đúng, hoặc huỷ.", task=T, impact=len(down))
            if due is not None:  # hạn đứng trước hạn của task nó phụ thuộc → lịch không thể đạt
                for d in _deps(con, T):
                    dr = _task_row(con, d)
                    dd = _eff_due(con, dr)[0]
                    if dr["status"] not in CLOSED and dd is not None and dd > due:
                        add("priority_drift", P, f"T{T} hạn {fmt_due(due)} sớm hơn hạn T{d} ({fmt_due(dd)}) mà nó chờ",
                            f"Lịch không thể đạt: task phải chờ T{d} xong.",
                            "Dời hạn một trong hai, hoặc bỏ phụ thuộc nếu không còn đúng.", task=T, impact=len(down))
            if st == "todo" and (r["priority"] or 2) == 1 and ts_now - (r["created_at"] or ts_now) > lim:
                n3 = con.execute("SELECT COUNT(*) FROM tasks WHERE plan_id=? AND priority>=3 AND status='done' "
                                 "AND finished_at>?", (P, r["created_at"])).fetchone()[0]
                if n3:
                    add("priority_drift", P, f"T{T} {r['title']}: ưu tiên 1 nhưng todo {_age_d(r['created_at'], ts_now)} ngày",
                        f"Trong thời gian đó {n3} task ưu tiên 3 của plan đã xong: ưu tiên ghi trên task không còn phản "
                        "ánh việc thật.", "Đặt lại ưu tiên (hạ xuống) hoặc làm ngay nếu vẫn quan trọng.", task=T,
                        impact=len(down))
            if st in ("blocked", "paused", "failed"):
                n_stop = con.execute("SELECT COUNT(*) FROM events WHERE task_id=? AND kind IN ('blocked','paused','failed')",
                                     (T,)).fetchone()[0]
                parts = len([x for x in re.split(r"\n\s*[-*•\d]|;", r["acceptance"] or "") if x.strip()])
                if n_stop >= 2 or parts >= 4:
                    add("split_candidate", P, f"T{T} {r['title']}: nên chia nhỏ",
                        (f"Đã dừng giữa chừng {n_stop} lần" if n_stop >= 2 else f"Acceptance gồm {parts} ý")
                        + "; phần làm được đang bị giữ chung với phần kẹt.",
                        "Tách thành task con: phần làm ngay được + phần chờ; task phía sau chỉ phụ thuộc phần cần thiết.",
                        task=T, impact=len(down))
        # task cha mọi con đã đóng mà cha chưa đóng (rollup bị lỡ)
        for r in con.execute("SELECT * FROM tasks WHERE plan_id=? AND status NOT IN ('done','cancelled') AND id IN "
                             "(SELECT DISTINCT parent_id FROM tasks WHERE parent_id IS NOT NULL)", (P,)).fetchall():
            if all(k["status"] in CLOSED for k in _children(con, r["id"])):
                add("parent_open", P, f"T{r['id']} {r['title']}: mọi task con đã đóng nhưng task cha còn '{r['status']}'",
                    "Tổng hợp từ task con bị lỡ.", "Đóng task cha (done) hoặc thêm task con còn thiếu.", task=r["id"])
    # plan trùng / bị thay thế: cùng project, cả hai còn task mở, chồng scope hoặc tên có ≥2 từ khoá chung
    act = [p for p in plans if p["status"] == "active" and con.execute(
        "SELECT 1 FROM tasks WHERE plan_id=? AND status NOT IN ('done','cancelled') LIMIT 1", (p["id"],)).fetchone()]
    others = con.execute("SELECT * FROM plans").fetchall()
    seen_pairs = set()
    for p in act:
        for o in others:
            if o["status"] == "on_hold":
                continue  # plan hoãn: đã tách có chủ đích, không coi là trùng / thay thế
            if o["id"] == p["id"] or o["repo"] != p["repo"] or (min(p["id"], o["id"]), max(p["id"], o["id"])) in seen_pairs:
                continue
            o_open = bool(o["status"] == "active" and con.execute(
                "SELECT 1 FROM tasks WHERE plan_id=? AND status NOT IN ('done','cancelled') LIMIT 1", (o["id"],)).fetchone())
            if not o_open and o["created_at"] <= p["created_at"]:
                continue  # plan cũ hơn đã xong: không phải "thay thế"
            if o_open and o["id"] in open_scope:
                osc = open_scope[o["id"]]
            else:  # plan đã xong: so cả scope task đã làm
                osc = _specific({s for (sc,) in con.execute("SELECT scope FROM tasks WHERE plan_id=? AND status<>'cancelled'"
                                                            + ("" if not o_open else " AND status<>'done'"), (o["id"],))
                                 for s in json.loads(sc or "[]")})
            common = _tokens(p["title"], p["repo"]) & _tokens(o["title"], o["repo"])
            sc_hit = bool(open_scope.get(p["id"]) and osc and _scope_overlap(open_scope[p["id"]], osc))
            if not sc_hit and len(common) < 2:
                continue
            seen_pairs.add((min(p["id"], o["id"]), max(p["id"], o["id"])))
            ack = max(_ack_ts(p, ts_now, after) or 0, _ack_ts(o, ts_now, after) or 0)
            if ack and _quiet_since(con, p["id"], ack) and _quiet_since(con, o["id"], ack):
                continue  # user đã rà soát cặp này, chưa có diễn biến mới
            old, new = (p, o) if p["created_at"] <= o["created_at"] else (o, p)
            why = ("Cùng sửa file/thư mục" + (f"; tên chung: {', '.join(sorted(common))}" if common else "")) if sc_hit \
                else f"Tên có từ khoá chung: {', '.join(sorted(common))}"
            if not o_open:
                why += f". P{o['id']} mới hơn và đã xong"
            add("overlap", old["id"], f"P{old['id']} {old['title']} ↔ P{new['id']} {new['title']}",
                why + ". Có thể trùng việc hoặc plan mới đã thay hướng của plan cũ.",
                f"Hỏi user: P{new['id']} thay P{old['id']}? → chuyển task còn cần sang P{new['id']}, huỷ phần còn lại, "
                f"đóng P{old['id']}. Hai việc khác nhau → nối phụ thuộc giữa task liên quan.",
                related=[f"P{new['id']}"])
    out.sort(key=lambda x: (-x["impact"], REVIEW_ORDER.index(x["kind"]) if x["kind"] in REVIEW_ORDER else 99))
    summary: dict[str, int] = {}
    for x in out:
        summary[x["kind"]] = summary.get(x["kind"], 0) + 1
    return {"scope": f"P{pid(plan_id)}" if plan_id else (repo or "ALL"), "plans": len(pids),
            "stale_days": sd, "summary": summary, "total": len(out), "findings": out[:limit],
            "truncated": max(0, len(out) - limit),
            "next": "Trình bày đề xuất cho user, CHỜ user chốt từng mục; áp dụng bằng 1 lần task_batch "
                    "(+ plan_update cho đóng plan / sửa context). Không tự áp dụng."}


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


# ───────────────────────── gợi ý dọn context (dùng bởi hook) ─────────────────────────
# Phiên càng nặng thì mỗi lượt gọi càng tốn (đọc lại toàn bộ context từ cache). Xong một task là lúc rẻ nhất để
# /clear: tiến độ đã nằm trong DB. Hook chỉ đo và nhắc; người dùng là người bấm /clear.

TAIL_CHUNK = 256 * 1024
TAIL_MAX = 4 * 1024 * 1024  # đo 460 phiên: 99% khoảng cách giữa hai lượt assistant < 2,9 MB
HINT_STEP = 50_000  # đã nhắc rồi thì chỉ nhắc lại khi context đổi thêm chừng này


def _tail_lines(path, max_bytes):
    """Các dòng trọn vẹn của file, từ cuối lên, đọc tối đa max_bytes."""
    with open(path, "rb") as f:
        pos = f.seek(0, os.SEEK_END)
        floor, parts = max(0, pos - max_bytes), []  # parts: các mảnh (ngược) của dòng chưa thấy điểm đầu
        while pos > floor:
            n = min(TAIL_CHUNK, pos - floor)
            pos -= n
            f.seek(pos)
            head, *rest = f.read(n).split(b"\n")
            if rest:
                yield rest.pop() + b"".join(reversed(parts))
                yield from reversed(rest)
                parts = []
            parts.append(head)
        if pos == 0:
            yield b"".join(reversed(parts))


def read_context(transcript_path, max_bytes=TAIL_MAX) -> dict | None:
    """Context hiện tại của phiên = usage của lượt assistant chính gần nhất trong transcript Claude Code.
    Trả {tokens, ts, ttl (giây)}; None khi không đọc được, hoặc phiên vừa compact (chưa có số mới)."""
    try:
        for line in _tail_lines(transcript_path, max_bytes):
            if b'"assistant"' not in line and b'"compact_boundary"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:  # dòng cuối đang ghi dở
                continue
            if not isinstance(d, dict) or d.get("isSidechain"):
                continue
            if d.get("subtype") == "compact_boundary":
                return None
            m = d.get("message")
            if d.get("type") != "assistant" or not isinstance(m, dict) or m.get("model") == "<synthetic>":
                continue
            u = m.get("usage")
            if not u:
                continue
            tokens = sum(u.get(k) or 0 for k in
                         ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            cc = u.get("cache_creation") or {}
            short = cc.get("ephemeral_5m_input_tokens") and not cc.get("ephemeral_1h_input_tokens")
            ts = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
            return {"tokens": tokens, "ts": ts, "ttl": 300 if short else 3600}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def context_rule(tokens, cfg, *, event="finish", ready=0, other_plan=False, expired=False, held=False,
                 autopilot=False, last_hint=None) -> str | None:
    """Có nên nhắc dọn context không → None | 'clear' (còn việc) | 'done' (hết việc) | 'idle' (cache đã hết hạn).
    event: 'finish' (vừa xong task / dừng chạy liên tục) | 'prompt' (người dùng vừa gửi tin).
    ready = số task agent sẵn sàng; other_plan = task kế thuộc plan khác; held = phiên còn giữ task in_progress;
    last_hint = context ở lần nhắc trước."""
    if not cfg.get("context_hint", True) or autopilot or held:  # /clear làm tắt autopilot + tạm dừng task đang giữ
        return None
    if last_hint is not None and abs(tokens - last_hint) < HINT_STEP:  # giảm nhiều = đã compact, tính lại từ đầu
        return None
    if event == "prompt":
        return "idle" if expired and tokens > cfg["context_hint_idle"] else None
    if tokens < cfg["context_hint_soft"]:
        return None
    if not ready:
        return "done"
    return "clear" if tokens > cfg["context_hint_hard"] or ready >= 2 or other_plan else None


def context_hint(con, session_id, transcript_path, repo, event="finish", plan_id=None, cfg=None) -> str | None:
    """Lời nhắc dọn context cho hook đính vào additionalContext, hoặc None. plan_id = plan của việc vừa xong."""
    cfg = cfg or load_config()
    if not cfg.get("context_hint", True):
        return None
    c = read_context(transcript_path)
    if not c or c["tokens"] < min(cfg["context_hint_soft"], cfg["context_hint_idle"]):
        return None
    s = con.execute("SELECT hint_ctx FROM sessions WHERE session_id=?", (session_id,)).fetchone()
    nxt, ready, other = None, 0, False
    if event == "finish":
        for p in ([plan_id] if plan_id else []) + [None]:  # ưu tiên task cùng plan, hết mới sang plan khác
            r = ready_tasks(con, p, repo=None if p else repo)
            if r["parallel_batch"]:
                nxt = r["parallel_batch"][0]
                ready = len(r["parallel_batch"]) + len(r["ready_but_scope_overlap_in_batch"])
                other = bool(plan_id) and not p
                break
    # run bật khi cwd chưa thuộc project thì chưa gắn phiên: cùng plan vẫn coi là đang chạy liên tục
    runs = _active_runs(con, session_id=session_id) or [
        r for r in (_active_runs(con, plan_id=plan_id) if plan_id else []) if not r["session_id"]]
    kind = context_rule(c["tokens"], cfg, event=event, ready=ready, other_plan=other,
                        expired=now() - c["ts"] > c["ttl"], held=bool(session_tasks(con, session_id)),
                        autopilot=bool(runs), last_hint=s and s["hint_ctx"])
    if not kind:
        return None
    with tx(con):
        con.execute("UPDATE sessions SET hint_ctx=? WHERE session_id=?", (c["tokens"], session_id))
    head = f"[agent_tasks] Phiên đang nặng ~{c['tokens'] // 1000}k token"
    tail = " Cách nói với người dùng: skill agent-tasks, mục Dọn context."
    if kind == "idle":
        return (f"{head} và đã nghỉ đủ lâu để cache hết hạn, làm tiếp ở đây phải nạp lại toàn bộ. Nếu yêu cầu mới không "
                "cần nội dung cũ của phiên: gợi ý người dùng /clear hoặc mở phiên mới trước khi làm." + tail)
    if kind == "done":
        return f"{head}, không còn task sẵn sàng. Khuyên người dùng làm việc sau ở phiên mới (hoặc /clear)." + tail
    return (f"{head}, mỗi lượt gọi đều đọc lại chừng đó. Trước khi làm tiếp {nxt['id']} ({_short(nxt['title'], 80)}): "
            "gợi ý người dùng /clear hoặc mở phiên mới." + tail)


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
    """Số liệu tổng quan: KPI, năng suất theo ngày, burn-up, phân bổ theo plan/project, task chạy lâu, việc hôm nay.
    days = khoảng xem (3 | 7 | 30…, tính cả hôm nay; 0 = toàn bộ thời gian): chỉ áp cho số liệu trong kỳ (period,
    status_counts, throughput, burnup, by_plan, by_repo). kpi, today, attention, longest_running luôn là hiện tại.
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
    midnight = datetime.fromtimestamp(ts_now, TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    if days <= 0:  # toàn bộ: từ ngày tạo task đầu tiên
        first = min((r["created_at"] for r in live if r["created_at"]), default=ts_now)
        days = max(1, round((midnight - datetime.fromtimestamp(first, TZ).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()) / 86400) + 1)
        in_range = live
        since = 0.0
    else:
        since = midnight - (days - 1) * 86400
        in_range = [r for r in live if max(r["created_at"] or 0, r["started_at"] or 0, r["finished_at"] or 0,
                                           r["last_event_at"] or 0) >= since]
    fin = [r for r in live if r["status"] == "done" and (r["finished_at"] or 0) >= since]
    cycle = sorted((r["finished_at"] - r["started_at"]) / 3600 for r in fin if r["started_at"] and r["finished_at"])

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
    }
    period = {"days": days, "active": len(in_range), "done": len(fin),
              "created": sum(1 for r in live if (r["created_at"] or 0) >= since),
              "cycle_median_h": pct(cycle, 0.5), "cycle_p90_h": pct(cycle, 0.9)}

    ids = [r["id"] for r in rows]
    ev = con.execute(f"SELECT task_id, kind, ts FROM events WHERE kind='started' AND ts>=? "
                     f"AND task_id IN ({','.join('?' * len(ids)) or 'NULL'})",
                     (since, *ids)).fetchall()
    day_list = [_day(ts_now - i * 86400) for i in range(days - 1, -1, -1)]
    thr = {d: {"done": set(), "started": set()} for d in day_list}
    for e in ev:
        d = _day(e["ts"])
        if d in thr:
            thr[d][e["kind"]].add(e["task_id"])
    for r in fin:  # theo finished_at: gồm cả task đánh dấu xong bằng tay (không có sự kiện 'done'), khớp burn-up
        d = _day(r["finished_at"] or 0)
        if d in thr:
            thr[d]["done"].add(r["id"])
    throughput = [{"day": d, "done": len(thr[d]["done"]), "started": len(thr[d]["started"])} for d in day_list]

    burn = []
    step = max(1, -(-days // 90))  # kỳ dài: lấy mẫu, tối đa ~90 điểm
    for i in range((days - 1) // step * step, -1, -step):
        end = datetime.fromtimestamp(ts_now - i * 86400, TZ).replace(hour=23, minute=59, second=59).timestamp()
        burn.append({"day": _day(end),
                     "scope": sum(1 for r in live if (r["created_at"] or 0) <= end),
                     "done": sum(1 for r in live if r["status"] == "done" and (r["finished_at"] or 9e12) <= end)})
    while len(burn) > 7 and burn[0]["scope"] == 0:  # bỏ đoạn đầu chưa có task
        burn.pop(0)

    by_plan: dict = {}
    by_repo: dict = {}
    for r in in_range:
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

    attention = _overview_attention(con, plan_id, project)
    return {"kpi": kpi, "period": period, "status_counts": counts(in_range), "throughput": throughput, "burnup": burn,
            "by_plan": sorted(plans, key=lambda x: x["id"]), "by_repo": sorted(repos, key=lambda x: -x["total"]),
            "longest_running": longest, "owners": owners,
            "attention": attention, "today": today_items(con, live, cls, attention),
            "priority_plans": [] if plan_id else priority_plans(con, live, cls, attention)}


# Lý do một việc vào danh sách hôm nay, gấp trước → sau
TODAY_ORDER = ("overdue", "due_today", "follow_up", "start", "woke", "custom", "failed", "blocked", "stale",
               "human", "paused", "next")


def today_items(con, rows, cls, attention, max_human=5, max_next=3) -> list[dict]:
    """Việc cần làm hôm nay: tính lại từ trạng thái hiện tại mỗi lần gọi (không lưu, không gọi LLM).
    Gồm mục Cần chú ý đang mở (mục đã ẩn / chưa tới ngày nhắc thì không có), hạn trong hôm nay, tới ngày bắt đầu dự
    kiến, vừa được đánh thức hôm nay, rồi gợi ý thêm: max_human việc của Người đã sẵn sàng (đang giữ chân nhiều task
    nhất) và max_next task agent nên giao tiếp — chỉ là gợi ý nên có giới hạn, danh sách đủ ở tab Bảng task.
    Mỗi task một dòng, gộp lý do; xếp theo lý do gấp nhất → số task đang phải chờ nó → ưu tiên."""
    ts_now = now()
    today = _day(ts_now)
    by = {f"T{r['id']}": r for r in rows}
    items: dict[str, dict] = {}

    def add(key, kind, **f):
        it = items.setdefault(key, {"task": None, "plan": None, "title": None, "action": None, "reasons": []})
        if kind not in it["reasons"]:
            it["reasons"].append(kind)
        for k, v in f.items():
            it[k] = it[k] or v

    for a in attention:
        r = by.get(a.get("task"))
        if a["kind"] == "paused" and r is not None and cls[r["id"]] == "waiting":
            continue  # còn chờ task khác, hôm nay chưa làm được
        own = a["kind"] == "custom"  # agent viết riêng: nội dung mục rõ hơn tiêu đề task
        add(a["id"] if own or r is None else a["task"], a["kind"], task=a.get("task"), plan=a.get("plan"),
            title=a["what"] if own or r is None else r["title"],
            action=None if a["id"].startswith("auto:") else a["action"])

    woke = {f"T{x[0]}" for x in con.execute("SELECT task_id, ts FROM events WHERE kind='woke' AND ts>?",
                                          (ts_now - 86400,)) if _day(x[1]) == today}
    for t, r in by.items():
        if r["status"] in CLOSED:
            continue
        f = {"task": t, "plan": f"P{r['plan_id']}", "title": r["title"]}
        due = _eff_due(con, r)[0]
        if due is not None and due >= ts_now and _day(due) == today:
            add(t, "due_today", **f)
        if cls[r["id"]] != "ready":
            continue
        if r["start_at"] and _day(r["start_at"]) <= today:
            add(t, "start", **f)
        if t in woke:
            add(t, "woke", **f)
        if r["assignee"] == "human":
            add(t, "human", **f)
    n = 0
    for x in ready_tasks(con, limit=1000)["parallel_batch"]:
        if n >= max_next:
            break
        if x["id"] in by and x["id"] not in items:
            add(x["id"], "next", task=x["id"], plan=x["plan_id"], title=x["title"])
            n += 1

    rank = {k: i for i, k in enumerate(TODAY_ORDER)}
    for it in items.values():
        r = by.get(it["task"])
        it["reasons"].sort(key=lambda k: rank.get(k, 99))
        it["assignee"] = (r["assignee"] or "agent") if r is not None else None
        it["priority"] = (r["priority"] or 2) if r is not None else 2
        it["due"] = fmt_due(_eff_due(con, r)[0]) if r is not None else None
        it["unlocks"] = len(_downstream(con, r["id"])) if r is not None else 0
    out = sorted(items.values(), key=lambda it: (rank.get(it["reasons"][0], 99), -it["unlocks"], it["priority"],
                                                  tid(it["task"]) if it["task"] else 0))
    extra = [it for it in out if it["reasons"] == ["human"]][max_human:]
    return [it for it in out if it not in extra]


DECISION_KINDS = ("custom", "failed", "blocked", "stale")  # cột Cần quyết của tab Tổng quan (QK trong dashboard.html)


def today_brief(con, project=None) -> dict:
    """Đúng các danh sách của tab Tổng quan (việc hôm nay · cần quyết · plan ưu tiên · đang chạy) dạng gọn cho agent,
    kèm đường dẫn project để đối chiếu thực tế. Chỉ đọc. Mỗi task chỉ ở một danh sách, như trên dashboard."""
    if project:
        names = {r[0] for r in con.execute("SELECT DISTINCT COALESCE(repo,'-') FROM plans WHERE status='active'")}
        if project not in names:
            raise TaskError(f"project {project!r} không có plan đang mở. Đang có: {', '.join(sorted(names)) or '(trống)'}")
    o = overview(con, project=project, days=7)
    late = {a["task"]: a["vars"]["days"] for a in o["attention"] if a["kind"] == "overdue"}
    waits = {i["task"]: i["unlocks"] for i in o["today"] if i["task"]}
    decisions = [{"alert_id": a["id"], "kind": a["kind"], "task": a["task"], "plan": a["plan"], "what": a["what"],
                  "why": a["why"], "action": a["action"], "since": a["since"], "waiting": waits.get(a["task"], 0),
                  "days_late": late.get(a["task"])} for a in o["attention"] if a["kind"] in DECISION_KINDS]
    decisions.sort(key=lambda d: (d["days_late"] is None, d["kind"] != "custom", -d["waiting"]))
    decided = {d["task"] for d in decisions if d["task"]}

    def item(i):
        r = _task_row(con, tid(i["task"]))
        return {"task": i["task"], "plan": i["plan"], "title": i["title"], "reasons": i["reasons"],
                "assignee": i["assignee"], "due": i["due"], "days_late": late.get(i["task"]), "waiting": i["unlocks"],
                "repo": r["repo"], "last_update": fmt_ts(r["last_event_at"] or r["updated_at"])}

    todo = [item(i) for i in o["today"] if i["reasons"][0] not in DECISION_KINDS and i["task"] not in decided]
    suggest = ("human", "paused", "next")
    repos = [r[0] for r in con.execute("SELECT DISTINCT repo FROM plans WHERE status='active' AND repo IS NOT NULL "
                                       "ORDER BY repo")]
    return {"now": fmt_ts(now()), "project": project or "ALL",
            "urgent": [i for i in todo if i["reasons"][0] not in suggest],
            "suggested": [i for i in todo if i["reasons"][0] in suggest],
            "decisions": decisions, "priority_plans": o["priority_plans"], "running": o["longest_running"],
            "done_today": o["kpi"]["done_today"],
            "projects": [{"name": n, "path": _repo_path(con, n)} for n in repos if not project or n == project],
            "note": "waiting = số task đang chờ việc này. Danh sách tính từ trạng thái đã ghi: việc làm xong mà chưa đánh "
                    "dấu vẫn hiện → đối chiếu thực tế, đề xuất, user chốt rồi mới ghi (task_batch)."}


PLAN_ORDER = ("overdue", "due_soon", "stuck", "human", "finishing")


def priority_plans(con, rows, cls, attention, min_held=2, max_finishing=3) -> list[dict]:
    """Plan nên xử lý trước, tính từ trạng thái hiện tại; plan không có lý do nào thì không vào danh sách. Lý do:
    overdue (plan / task quá hạn) · due_soon (hạn ≤ DUE_SOON_H) · stuck (có việc bị chặn, lỗi, cần chốt, im lặng) ·
    human (việc của Người đã tới lượt đang giữ chân task khác) · finishing (còn ≤ 2 việc, đã xong ≥ 80%).
    held = số task phải chờ các việc kẹt / việc của Người đó; stuck / human chỉ tính khi held ≥ min_held (kẹt lẻ đã có
    ở Cần quyết), finishing lấy tối đa max_finishing plan — danh sách phải chọn lọc mới có ích. Xếp: gấp về hạn trước, rồi held nhiều, rồi sắp xong."""
    ts_now = now()
    att: dict[str, dict[str, set]] = {}
    for a in attention:  # theo mục Cần chú ý: mục đã ẩn / đang hẹn nhắc lại thì không tính
        kind = "overdue" if a["kind"] == "overdue" else "stuck" if a["kind"] in ("custom", "failed", "blocked", "stale") \
            else None
        if kind and a.get("plan"):
            att.setdefault(a["plan"], {}).setdefault(kind, set()).add(a.get("task") or a["id"])
    by: dict[int, list] = {}
    for r in rows:
        by.setdefault(r["plan_id"], []).append(r)
    out = []
    for p, rs in by.items():
        open_ = [r for r in rs if r["status"] not in CLOSED]
        if not open_:
            continue
        a = att.get(f"P{p}", {})
        plan_due = con.execute("SELECT due_at FROM plans WHERE id=?", (p,)).fetchone()[0]
        dues = [d for d in [plan_due] + [_eff_due(con, r)[0] for r in open_] if d is not None and d >= ts_now]
        blockers = {t for t in a.get("stuck", ()) if t.startswith("T")}
        human = {f"T{r['id']}": _downstream(con, r["id"]) for r in open_
                 if r["assignee"] == "human" and cls[r["id"]] == "ready"}
        human = {t: d for t, d in human.items() if d and t not in blockers}
        held: set[int] = set().union(*(_downstream(con, tid(t)) for t in blockers), *human.values())
        done = len(rs) - len(open_)
        n = {"overdue": len(a.get("overdue", ())) or int(plan_due is not None and plan_due < ts_now),
             "due_soon": sum(1 for d in dues if d - ts_now <= DUE_SOON_H * 3600),
             "stuck": len(a.get("stuck", ())), "human": len(human),
             "finishing": len(open_) if len(open_) <= 2 and done >= 0.8 * len(rs) else 0}
        reasons = [k for k in PLAN_ORDER if n[k] and (k not in ("stuck", "human") or len(held) >= min_held)]
        if reasons:
            out.append({"plan": f"P{p}", "title": rs[0]["plan_title"], "done": done, "total": len(rs),
                        "reasons": reasons, "n": n, "held": len(held), "due": fmt_due(min(dues)) if dues else None})
    tier = {"overdue": 0, "due_soon": 1, "stuck": 2, "human": 2, "finishing": 3}
    out.sort(key=lambda x: (tier[x["reasons"][0]], -x["held"], -x["n"]["overdue"],
                            x["total"] - x["done"], pid(x["plan"])))
    skip = [x for x in out if x["reasons"][0] == "finishing"][max_finishing:]
    return [x for x in out if x not in skip]


def _overview_attention(con, plan_id, project) -> list[dict]:
    att = report(con, plan_id)["attention"]
    if plan_id or not project:
        return att
    pids = {f"P{r[0]}" for r in con.execute(
        "SELECT id FROM plans WHERE status='active' AND COALESCE(repo,'-')=?", (project,))}
    return [x for x in att if x.get("plan") in pids]
