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
  python3 install.py codex [uninstall]    # cài / gỡ cho Codex CLI: MCP + skill (chưa có hook)
  python3 install.py dashboard            # bật dashboard (nếu chưa chạy) + mở trình duyệt
  python3 install.py dashboard stop|restart
  python3 install.py update               # git pull + cài lại những gì đã cài (Claude Code/Codex) + restart dashboard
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
CODEX_SKILL_DST = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "skills" / "agent-tasks"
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


def _remove_skill(dst=None):
    """Gỡ skill do install.py tạo (symlink hoặc bản chép có đánh dấu); không đụng thư mục của người khác."""
    dst = dst or SKILL_DST
    if dst.is_symlink():
        dst.unlink()
    elif (dst / SKILL_COPY_MARK).exists():
        for p in [dst, *dst.rglob("*")]:  # Windows: copytree chép cả cờ read-only → rmtree bị từ chối
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD | (stat.S_IEXEC if p.is_dir() else 0))
        shutil.rmtree(dst)
    elif dst.exists():
        sys.exit(f"{dst} đã tồn tại và không do install.py tạo — xoá/đổi tên rồi chạy lại")


def _install_skill(dst=None):
    dst = dst or SKILL_DST
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        dst.symlink_to(SKILL_SRC, target_is_directory=True)
        return "symlink"
    except OSError:  # Windows chưa bật Developer Mode / không có quyền admin
        shutil.copytree(SKILL_SRC, dst)
        (dst / SKILL_COPY_MARK).write_text(
            "Bản chép từ repo agent-tasks; sửa skill trong repo rồi chạy lại install.py.\n", encoding="utf-8")
        return "bản chép (không tạo được symlink — sửa skill thì chạy lại install.py)"


def _free_locked_exes():
    """Windows: không ghi đè được .exe đang chạy (MCP server bản cũ của phiên Claude/Codex đang mở),
    nhưng đổi tên được → đổi tên để uv sync ghi bản mới; bản cũ dọn ở lần sau khi không còn ai giữ."""
    if os.name != "nt":
        return
    scripts = ROOT / ".venv" / "Scripts"
    for old in scripts.glob("agent-tasks-*.exe.old-*"):
        try:
            old.unlink()
        except OSError:
            pass
    for exe in scripts.glob("agent-tasks-*.exe"):
        try:
            exe.rename(exe.with_name(f"{exe.name}.old-{int(time.time())}"))
        except OSError:
            pass


def _uv_sync():
    """Trả về cờ uv cần thêm. Lỗi SSL (proxy/antivirus chặn chứng chỉ) → thử lại dùng kho chứng chỉ hệ thống."""
    _free_locked_exes()
    cmd = [UV, "sync", "-q", "--project", str(ROOT)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode == 0:
        return []
    r2 = subprocess.run(cmd + ["--native-tls"], capture_output=True, text=True)
    if r2.returncode == 0:
        print("uv sync: dùng --native-tls (kho chứng chỉ hệ thống)")
        return ["--native-tls"]
    sys.exit(f"uv sync lỗi (chưa thay đổi gì):\n{r2.stderr or r.stderr}")


def _mcp_cmd(uv_flags):
    # chạy bằng `python -m` thay cho agent-tasks-mcp.exe: không giữ khoá file .exe nên update không vướng
    return ["uv", "run", "--quiet", *uv_flags, "--project", str(ROOT), "python", "-m", "agent_tasks.server"]


def install(uninstall=False):
    global UV
    tools = {t: shutil.which(t) for t in ("claude", "uv")}
    for t, p in tools.items():
        if not p:
            sys.exit(f"thiếu lệnh '{t}' trong PATH")
    claude, UV = tools["claude"], tools["uv"]  # đường dẫn đầy đủ: Windows không tự tìm claude.cmd
    py = None if uninstall else find_python()
    uv_flags = None if uninstall else _uv_sync()  # trước mọi bước gỡ: lỗi thì dừng khi chưa đụng gì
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
    subprocess.run([claude, "mcp", "add", "-s", "user", "agent_tasks", "--", *_mcp_cmd(uv_flags)], check=True)
    skill_mode = _install_skill()
    _migrate_old()
    if not core.CONFIG_PATH.exists():
        core.save_config(core.load_config())
    core.DATA_DIR.mkdir(parents=True, exist_ok=True)
    print(f"đã cài: MCP user-scope agent_tasks, 6 hook (python {py}), skill agent-tasks ({skill_mode}), "
          "quyền mcp__agent_tasks")
    list_projects()


def install_codex(uninstall=False):
    """Codex CLI: đăng ký MCP agent_tasks (mức user, ~/.codex/config.toml) + skill ở ~/.codex/skills.
    Chưa cài hook cho Codex → không tự bật dashboard, không chặn dừng khi task chưa cập nhật."""
    global UV
    tools = {t: shutil.which(t) for t in ("codex", "uv")}
    for t, p in tools.items():
        if not p:
            sys.exit(f"thiếu lệnh '{t}' trong PATH")
    codex, UV = tools["codex"], tools["uv"]
    uv_flags = None if uninstall else _uv_sync()
    _remove_skill(CODEX_SKILL_DST)
    subprocess.run([codex, "mcp", "remove", "agent_tasks"], capture_output=True)
    if uninstall:
        return print("đã gỡ khỏi Codex (giữ config + DB)")
    subprocess.run([codex, "mcp", "add", "agent_tasks", "--", *_mcp_cmd(uv_flags)], check=True)
    skill_mode = _install_skill(CODEX_SKILL_DST)
    _migrate_old()
    if not core.CONFIG_PATH.exists():
        core.save_config(core.load_config())
    core.DATA_DIR.mkdir(parents=True, exist_ok=True)
    print(f"đã cài cho Codex: MCP agent_tasks, skill agent-tasks ({skill_mode}). Chưa có hook: "
          "mở dashboard bằng cách nói \"mở dashboard\" với Codex, hoặc `python3 install.py dashboard`")
    list_projects()


def _claude_installed():
    try:
        return MARK in SETTINGS.read_text(encoding="utf-8")
    except OSError:
        return False


def _codex_installed():
    if CODEX_SKILL_DST.is_symlink() or (CODEX_SKILL_DST / SKILL_COPY_MARK).exists():
        return True
    codex = shutil.which("codex")
    return bool(codex) and subprocess.run([codex, "mcp", "get", "agent_tasks"], capture_output=True).returncode == 0


def dashboard(action="open"):
    if action in ("stop", "restart"):
        r = core.stop_dashboard()
        if not r["stopped"]:
            sys.exit(f"không tắt được dashboard: {r.get('error')}")
        print("đã tắt dashboard" if r["was_running"] else "dashboard không chạy")
        if action == "stop":
            return
    r = core.ensure_dashboard(wait=5.0, open_browser=action == "open")
    print(r["url"] if r["running"] else f"dashboard chưa lên — xem log {core.DATA_DIR / 'dashboard.log'}")


def update():
    """git pull rồi chạy install.py MỚI (bản vừa kéo về) để cài lại phần đã cài."""
    git = shutil.which("git") or sys.exit("thiếu lệnh 'git' trong PATH")
    head = lambda: subprocess.run([git, "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
                                  capture_output=True, text=True).stdout.strip()
    old = head()
    r = subprocess.run([git, "-C", str(ROOT), "pull", "--ff-only"], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit("git pull lỗi (repo có sửa đổi chưa commit hoặc lệch nhánh?): " + (r.stderr or r.stdout).strip())
    new = head()
    print(f"code: {old} → {new}" if old != new else f"code đã mới nhất ({new})")
    # chạy bằng tiến trình mới để dùng install.py/core.py vừa kéo về, không phải bản đang nạp trong bộ nhớ
    sys.exit(subprocess.run([sys.executable, str(ROOT / "install.py"), "_reinstall"]).returncode)


def _reinstall():
    done = []
    if _claude_installed():
        install()
        done.append("Claude Code")
    if _codex_installed():
        install_codex()
        done.append("Codex")
    if not done:
        sys.exit("chưa cài cho Claude Code hay Codex — chạy `install.py` hoặc `install.py codex` trước")
    r = core.stop_dashboard()
    if r["was_running"] and r["stopped"]:
        core.ensure_dashboard(wait=5.0)
        print(f"đã khởi động lại dashboard: {r['url']}")
    elif not r["stopped"]:
        print(f"chưa khởi động lại dashboard: {r.get('error')}")
    print(f"đã cập nhật: {', '.join(done)}. Gọi qua tool upgrade_software thì MCP tự nạp bản mới; nếu chưa thấy tool mới: /mcp → Reconnect agent_tasks (hoặc mở phiên mới).")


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
    elif cmd == "dashboard" and (len(a) == 1 or a[1] in ("open", "stop", "restart")):
        dashboard(a[1] if len(a) > 1 else "open")
    elif cmd == "update":
        update()
    elif cmd == "_reinstall":
        _reinstall()
    elif cmd == "codex":
        install_codex(uninstall=len(a) > 1 and a[1] in ("uninstall", "--uninstall"))
    elif cmd == "check":
        print(core.resolve_project(a[1] if len(a) > 1 else os.getcwd()) or "không thuộc project nào")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
