#!/usr/bin/env python3
"""Cài và quản lý agent_tasks cho Claude Code (mức user: mọi phiên, worktree, subagent).

  python3 install.py                      # cài / cài lại (idempotent, backup ~/.claude/settings.json)
  python3 install.py uninstall            # gỡ hook, MCP, skill, quyền (giữ config + DB)
  python3 install.py add <path> [--name N] [--strict] [--marker]
                                          # bật cho project: ghi vào config máy này,
                                          # --marker: tạo <path>/.agent_tasks.json (commit để cả team dùng)
  python3 install.py remove <path>        # bỏ khỏi config
  python3 install.py list                 # project đang bật + nơi lưu config/DB
  python3 install.py all on|off           # bật cho MỌI git repo (không cần khai báo từng project)
  python3 install.py check [<path>]       # thư mục này có thuộc project nào không
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from agent_tasks import core  # noqa: E402

SETTINGS = Path.home() / ".claude" / "settings.json"
SKILL_SRC = ROOT / "skill" / "agent-tasks"
SKILL_DST = Path.home() / ".claude" / "skills" / "agent-tasks"
SKILL_COPY_MARK = ".installed-by-agent-tasks"  # đánh dấu bản chép (khi không tạo được symlink)
MARK = "agent_tasks/hooks.py"
MIN_PY = (3, 11)
UV = "uv"


def _py_ok(exe):
    try:
        r = subprocess.run([exe, "-c", "import sys; print(sys.version_info >= (3, 11))"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() == "True"
    except (OSError, subprocess.SubprocessError):
        return False


def find_python():
    """Python ≥3.11 cố định cho hook (không dùng python của .venv vì venv có thể bị dựng lại).
    Thứ tự: AGENT_TASKS_PYTHON → python đang chạy install.py (bản gốc nếu đang trong venv) → tìm trong PATH."""
    env = os.environ.get("AGENT_TASKS_PYTHON")
    if env:
        exe = shutil.which(env) or env
        if not _py_ok(exe):
            sys.exit(f"AGENT_TASKS_PYTHON={env} không chạy được hoặc thấp hơn Python 3.11")
        return Path(exe).resolve()
    if sys.version_info >= MIN_PY:
        base = Path(getattr(sys, "_base_executable", "") or sys.executable)
        return (base if base.exists() else Path(sys.executable)).resolve()
    names = ["python3.14", "python3.13", "python3.12", "python3.11", "python3", "python"]
    for exe in filter(None, map(shutil.which, names)):
        if _py_ok(exe):
            return Path(exe).resolve()
    sys.exit("không tìm thấy Python ≥ 3.11 — cài bản mới hoặc đặt AGENT_TASKS_PYTHON=<đường dẫn python>")


def hook_cmd(py, arg):
    # ngoặc kép + dấu "/" để chạy được cả khi đường dẫn có dấu cách, trên bash lẫn cmd của Windows
    return f'"{py.as_posix()}" "{(ROOT / "agent_tasks" / "hooks.py").as_posix()}" {arg}'
HOOKS = {
    "SessionStart": ("^(startup|resume|clear|compact)$", "session-start"),
    "UserPromptSubmit": (None, "prompt"),
    "PostToolUse": ("mcp__agent_tasks__.*|Edit|Write|MultiEdit|NotebookEdit", "post-tool"),
    "Stop": (None, "stop"),
    "SubagentStop": (None, "subagent-stop"),
    "SessionEnd": (None, "session-end"),
}
PERM = "mcp__agent_tasks"


def _strip(cfg):
    for ev, groups in list(cfg.get("hooks", {}).items()):
        groups[:] = [g for g in groups if not any(MARK in h.get("command", "") for h in g.get("hooks", []))]
        if not groups:
            del cfg["hooks"][ev]
    allow = cfg.get("permissions", {}).get("allow", [])
    if PERM in allow:
        allow.remove(PERM)


def _migrate_old():
    """Bản cũ để config.json/data/ trong thư mục code → chuyển sang thư mục user."""
    old_cfg, old_db = ROOT / "config.json", ROOT / "data" / "hub.db"
    if old_cfg.exists() and not core.CONFIG_PATH.exists():
        old = json.loads(old_cfg.read_text(encoding="utf-8"))
        cfg = core.load_config()
        cfg["projects"] = old.get("repos", [])
        for k in ("strict", "stale_minutes", "dashboard_port"):
            if k in old:
                cfg[k] = old[k]
        core.save_config(cfg)
        old_cfg.rename(old_cfg.with_suffix(".json.migrated"))
        print(f"chuyển config → {core.CONFIG_PATH}")
    new_db = Path(core.load_config()["db"])
    if old_db.exists() and not new_db.exists():
        new_db.parent.mkdir(parents=True, exist_ok=True)
        for suf in ("", "-wal", "-shm"):
            if Path(str(old_db) + suf).exists():
                shutil.move(str(old_db) + suf, str(new_db) + suf)
        print(f"chuyển DB → {new_db}")


def _remove_skill():
    """Gỡ skill do install.py tạo (symlink hoặc bản chép có đánh dấu); không đụng thư mục của người khác."""
    if SKILL_DST.is_symlink():
        SKILL_DST.unlink()
    elif (SKILL_DST / SKILL_COPY_MARK).exists():
        for p in [SKILL_DST, *SKILL_DST.rglob("*")]:  # Windows: copytree chép cả cờ read-only → rmtree bị từ chối
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD | (stat.S_IEXEC if p.is_dir() else 0))
        shutil.rmtree(SKILL_DST)
    elif SKILL_DST.exists():
        sys.exit(f"{SKILL_DST} đã tồn tại và không do install.py tạo — xoá/đổi tên rồi chạy lại")


def _install_skill():
    SKILL_DST.parent.mkdir(parents=True, exist_ok=True)
    try:
        SKILL_DST.symlink_to(SKILL_SRC, target_is_directory=True)
        return "symlink"
    except OSError:  # Windows chưa bật Developer Mode / không có quyền admin
        shutil.copytree(SKILL_SRC, SKILL_DST)
        (SKILL_DST / SKILL_COPY_MARK).write_text(
            "Bản chép từ repo agent-tasks; sửa skill trong repo rồi chạy lại install.py.\n", encoding="utf-8")
        return "bản chép (không tạo được symlink — sửa skill thì chạy lại install.py)"


def _uv_sync():
    """Trả về cờ uv cần thêm. Lỗi SSL (proxy/antivirus chặn chứng chỉ) → thử lại dùng kho chứng chỉ hệ thống."""
    cmd = [UV, "sync", "-q", "--project", str(ROOT)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode == 0:
        return []
    if subprocess.run(cmd + ["--native-tls"]).returncode == 0:
        print("uv sync: dùng --native-tls (kho chứng chỉ hệ thống)")
        return ["--native-tls"]
    sys.exit(f"uv sync lỗi:\n{r.stderr}")


def install(uninstall=False):
    global UV
    tools = {t: shutil.which(t) for t in ("claude", "uv")}
    for t, p in tools.items():
        if not p:
            sys.exit(f"thiếu lệnh '{t}' trong PATH")
    claude, UV = tools["claude"], tools["uv"]  # đường dẫn đầy đủ: Windows không tự tìm claude.cmd
    py = None if uninstall else find_python()
    _remove_skill()  # trước khi sửa settings: dừng sớm nếu thư mục skill là của người khác
    cfg = json.loads(SETTINGS.read_text(encoding="utf-8")) if SETTINGS.exists() else {}
    if SETTINGS.exists():
        shutil.copy(SETTINGS, SETTINGS.with_suffix(f".json.bak-agent_tasks-{int(time.time())}"))
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    _strip(cfg)
    if not uninstall:
        for ev, (matcher, arg) in HOOKS.items():
            g = {"hooks": [{"type": "command", "command": hook_cmd(py, arg), "timeout": 10}]}
            if matcher:
                g = {"matcher": matcher, **g}
            cfg.setdefault("hooks", {}).setdefault(ev, []).append(g)
        cfg.setdefault("permissions", {}).setdefault("allow", []).append(PERM)
    SETTINGS.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    subprocess.run([claude, "mcp", "remove", "-s", "user", "agent_tasks"], capture_output=True)
    if uninstall:
        return print("đã gỡ (giữ config + DB)")
    uv_flags = _uv_sync()
    subprocess.run([claude, "mcp", "add", "-s", "user", "agent_tasks", "--",
                    "uv", "run", "--quiet", *uv_flags, "--project", str(ROOT), "agent-tasks-mcp"], check=True)
    skill_mode = _install_skill()
    _migrate_old()
    if not core.CONFIG_PATH.exists():
        core.save_config(core.load_config())
    core.DATA_DIR.mkdir(parents=True, exist_ok=True)
    print(f"đã cài: MCP user-scope agent_tasks, 6 hook (python {py}), skill agent-tasks ({skill_mode}), "
          "quyền mcp__agent_tasks")
    list_projects()


def add(path, name=None, strict=False, marker=False):
    p = Path(path).expanduser().resolve()
    if not p.is_dir():
        sys.exit(f"không có thư mục {p}")
    if marker:
        m = p / core.MARKER
        m.write_text(json.dumps({"name": name or p.name, **({"strict": True} if strict else {})},
                                ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return print(f"tạo {m} — commit file này để mọi máy/người trong repo cùng bật")
    cfg = core.load_config()
    cfg["projects"] = [x for x in cfg["projects"] if Path(x["path"]).expanduser().resolve() != p]
    entry = {"name": name or p.name, "path": str(p).replace(str(Path.home()), "~", 1)}
    if strict:
        entry["strict"] = True
    cfg["projects"].append(entry)
    core.save_config(cfg)
    print(f"bật: {entry['name']} → {entry['path']}")


def remove(path):
    p = Path(path).expanduser().resolve()
    cfg = core.load_config()
    n = len(cfg["projects"])
    cfg["projects"] = [x for x in cfg["projects"] if Path(x["path"]).expanduser().resolve() != p]
    core.save_config(cfg)
    print("đã bỏ" if len(cfg["projects"]) < n else "không có trong config (nếu bật bằng .agent_tasks.json thì xoá file đó)")


def list_projects():
    cfg = core.load_config()
    print(f"config: {core.CONFIG_PATH}\nDB:     {cfg['db']}\ndashboard: http://127.0.0.1:{cfg['dashboard_port']}")
    print(f"mọi git repo: {'BẬT' if cfg['all_git_repos'] else 'tắt'} · strict mặc định: {cfg['strict']}")
    for x in cfg["projects"]:
        print(f"  - {x.get('name')}: {x['path']}{' (strict)' if x.get('strict') else ''}")
    print(f"  + mọi repo có file {core.MARKER} ở gốc")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    a = sys.argv[1:]
    cmd = a[0] if a else "install"
    if cmd == "install":
        install()
    elif cmd in ("uninstall", "--uninstall"):
        install(uninstall=True)
    elif cmd == "add" and len(a) >= 2:
        name = a[a.index("--name") + 1] if "--name" in a else None
        add(a[1], name, "--strict" in a, "--marker" in a)
    elif cmd == "remove" and len(a) == 2:
        remove(a[1])
    elif cmd == "list":
        list_projects()
    elif cmd == "all" and len(a) == 2 and a[1] in ("on", "off"):
        cfg = core.load_config()
        cfg["all_git_repos"] = a[1] == "on"
        core.save_config(cfg)
        list_projects()
    elif cmd == "check":
        print(core.resolve_project(a[1] if len(a) > 1 else os.getcwd()) or "không thuộc project nào")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
