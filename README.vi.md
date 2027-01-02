# Agent Tasks

[English](README.md) | **Tiếng Việt**

MCP server quản lý task cho Claude Code và Codex: plan → task (phụ thuộc, task con, scope) → chạy song song → cập nhật bắt buộc → dashboard.
Dùng chung cho **nhiều project**, mỗi máy một DB và một dashboard.

**Toàn bộ chạy hoàn toàn trên máy local của bạn.** Task lưu trong một file SQLite trên máy, dashboard chỉ nghe ở
`127.0.0.1`, không gửi dữ liệu lên server nào: không tài khoản, không cloud, không telemetry. Chỉ cần mạng lúc cài
đặt (clone repo, tải thư viện).

![Tab Tổng quan](docs/images/overview-vi.png)

![Bảng task với khung chi tiết task](docs/images/board-vi.png)

![Sơ đồ: chuỗi task phụ thuộc xếp theo đợt, chuỗi liên plan được gom lên đầu](docs/images/map-vi.png)

![Gantt: mỗi task trên trục thời gian thật, vạch Bây giờ, hạn chót, task chưa bắt đầu là khung nét đứt](docs/images/gantt-vi.png)

| Thành phần | File |
|---|---|
| Lõi + SQLite (WAL) | `agent_tasks/core.py` |
| MCP stdio (29 tool) | `agent_tasks/server.py` |
| Hook ép quy trình | `agent_tasks/hooks.py` |
| Dashboard: Tổng quan (việc cần làm hôm nay, việc cần quyết, KPI, burn-up theo khoảng thời gian), Bảng task dạng Cột / Sơ đồ / Gantt, Nhật ký; EN · VI | `agent_tasks/dashboard.py` + `dashboard.html` |
| Skill quy trình | `skill/agent-tasks/SKILL.md` |
| Cài đặt + quản lý project | `install.py` |

Dữ liệu theo user, tách khỏi code (code đặt đâu cũng được):

| | Mặc định | Đổi bằng biến môi trường |
|---|---|---|
| Config | `~/.config/agent_tasks/config.json` | `AGENT_TASKS_CONFIG` |
| DB + log dashboard | `~/.local/share/agent_tasks/` | `AGENT_TASKS_DATA` (hoặc `AGENT_TASKS_DB` cho riêng file DB) |

## Cách dùng

Cài xong thì cứ nói chuyện với agent; skill tự đổi các yêu cầu này thành lệnh gọi tool.
Muốn chắc agent theo đúng quy trình thì gọi skill ở đầu câu: `/agent-tasks <yêu cầu>`.

| Muốn làm | Nói với Claude Code / Codex |
|---|---|
| Bật cho một project | `Thêm project /path/to/project-repo/ vào agent-tasks` hoặc `Thêm @project-repo/ vào agent-tasks` |
| Biến plan thành task | `Chia task từ docs/plan/feature-x.md bằng agent-tasks` (hoặc mô tả việc cần làm) |
| Làm việc tiếp theo | `Làm task tiếp theo` · `Làm T12` |
| Chạy song song | `Chạy song song các task sẵn sàng bằng subagent` |
| Xem dashboard | `Mở dashboard` · `Báo cáo tiến độ P3` |
| Làm tiếp hôm sau | Ở phiên mới: `Tiếp tục P3` |
| Sửa nhiều task một lúc | `Dời hạn mọi task của P3 sang thứ Sáu` |
| Rà soát plan đã chạy lâu | `Replan P5` · `Rà soát các plan` · `Dọn plan` |

Khi đang làm một task, agent phải báo tiến độ và kết thúc task (`done` / `blocked` / `paused`) trước khi dừng lượt.
Với Claude Code, hook ép việc này. Trên dashboard bạn theo dõi trực tiếp, bấm **ⓘ** để xem mục tiêu và bối cảnh của plan,
đặt ngày bắt đầu và hạn, đánh dấu task bị chặn hoặc đã xong. Task giao cho bạn (assignee `human`) thì agent không tự nhận.

## Cài đặt

### Claude Code

Copy prompt sau, paste vào Claude Code:

```text
Cài đặt https://github.com/getlogidata/agent-tasks
```

### Codex

Copy prompt sau, paste vào Codex:

```text
Cài đặt https://github.com/getlogidata/agent-tasks cho Codex
```

Trên Codex có MCP server và skill, **chưa có hook**: dashboard không tự bật (xem [Mở dashboard](#mở-dashboard))
và không có gì chặn kết thúc lượt khi task chưa được cập nhật. Phiên Codex vẫn hiện ở tab Nhật ký ("Phiên agent (24h)",
nhãn Codex): MCP server tự ghi phiên, và khi Codex đóng thì task phiên đó còn giữ chuyển `paused`.

### Mở dashboard

- Trong Claude Code hoặc Codex, chỉ cần nói **"mở dashboard"** → tool `dashboard_open` tự bật nếu chưa chạy, mở trình duyệt và trả link.
- Từ terminal: `python3 install.py dashboard` (làm y như trên, chạy trong thư mục repo).
  Tắt / khởi động lại: `python3 install.py dashboard stop` / `restart` (chỉ tắt khi cổng đúng là dashboard agent_tasks).
- Với Claude Code, dashboard còn tự bật mỗi khi mở phiên, ở http://127.0.0.1:8765 (đổi cổng bằng `dashboard_port`).

### Các bước cho agent thực hiện cài đặt

**Cần có:** `git`, [uv](https://docs.astral.sh/uv/), Python ≥ 3.11, và CLI `claude` hoặc `codex`. Chạy trên macOS, Linux và Windows
(Windows dùng `python` thay cho `python3` ở dưới).

1. Clone repo vào một chỗ cố định, ví dụ `~/agent-tasks` (đã clone rồi thì `git pull`). Đường dẫn hook/MCP/skill là tuyệt đối, đừng cài từ thư mục tạm.
2. Cài cho user:
   - Claude Code: `python3 install.py` → MCP mức user + 6 hook trong `~/.claude/settings.json` (có backup) + skill + quyền.
   - Codex: `python3 install.py codex` → MCP trong `~/.codex/config.toml` + skill trong `~/.codex/skills`.
3. Hỏi user muốn bật cho project nào, rồi:
   ```bash
   python3 install.py add ~/code/project-a            # khai báo trong config của máy này
   python3 install.py add ~/code/project-b --marker   # hoặc tạo .agent_tasks.json trong repo → commit cho cả team
   python3 install.py all on                          # hoặc bật cho MỌI git repo
   ```
4. Kiểm tra: `python3 install.py list`, rồi `claude mcp get agent_tasks` (Status: ✔ Connected) hoặc `codex mcp list`.
5. Nhắc user mở **phiên mới** trong project. Với Claude Code, đầu phiên có khối `[agent_tasks] Project "<tên>"…`
   và dashboard tự bật ở http://127.0.0.1:8765.

`install.py` tự lo: tìm Python ≥ 3.11 cho hook (hoặc `AGENT_TASKS_PYTHON`), đường dẫn có dấu cách,
chép skill khi Windows không tạo được symlink (sửa skill thì chạy lại `install.py`), và thử lại `uv sync` với
`--native-tls` khi proxy chặn chứng chỉ SSL. Gỡ: `install.py uninstall` / `install.py codex uninstall`.

### Cập nhật

Khi repo trên GitHub có thay đổi, làm một lần trên mỗi máy. Dán vào Claude Code hoặc Codex:

```text
update version agent-tasks
```

Câu này gọi tool `upgrade_software`. (Còn "cập nhật task…" là cập nhật trạng thái task, việc khác.)
Không dùng Claude/Codex, hoặc máy đang ở bản cũ chưa có tool đó, thì chạy trong thư mục repo:

```bash
python3 install.py update
```

Cả hai cách đều `git pull --ff-only`, cài lại những gì đã cài (Claude Code và/hoặc Codex) bằng chính `install.py` vừa kéo về,
và khởi động lại dashboard nếu đang chạy. Sau đó mở **phiên mới** để MCP server nạp code mới.
Nếu pull lỗi (repo có sửa đổi tại chỗ hoặc lệch nhánh) thì xử lý git trước rồi chạy lại.

### Project được nhận diện thế nào

Từ thư mục làm việc của phiên Claude, theo thứ tự ưu tiên:

1. File `.agent_tasks.json` gần nhất khi đi ngược lên thư mục cha: `{"name": "...", "strict": true}`; `{"enabled": false}` để **tắt** (kể cả khi đang `all on`).
2. `projects` trong config (đường dẫn khớp dài nhất thắng; khai báo thư mục con như `repo/code/apps/de` được).
3. `all_git_repos: true` → gốc git repo; worktree quy về repo chính nên cùng tên project.

Ngoài các project đó: hook im lặng, tool MCP vẫn gọi được nhưng không bị ép.

### Tuỳ chọn trong `config.json`

| Khoá | Ý nghĩa |
|---|---|
| `projects` | `[{name, path, strict?}]` — sửa bằng `install.py add/remove` |
| `all_git_repos` | bật cho mọi git repo |
| `strict` | mặc định `false`; `true` = chặn dừng cả khi sửa file mà không gắn task |
| `stale_minutes` | task in_progress im lặng quá số phút này bị đánh dấu "im lặng" (mặc định 30) |
| `review_stale_days` | `plan_review` coi plan / task bị chặn không có sự kiện quá số ngày này là ngủ / kẹt lâu (mặc định 7) |
| `review_after_days` | nhắc replan plan chưa rà soát quá số ngày này; plan đã rà soát thì ẩn phát hiện trong khoảng này (mặc định 7; `0` = tắt nhắc) |
| `context_hint` | mặc định `true`; `false` = không bao giờ gợi ý dọn phiên nặng |
| `context_hint_soft` | từ mức token này, gợi ý sau khi xong task nếu còn ít nhất 2 task agent sẵn sàng hoặc task kế thuộc plan khác (mặc định 150000) |
| `context_hint_hard` | trên mức này, còn 1 task agent sẵn sàng là gợi ý (mặc định 200000) |
| `context_hint_idle` | trên mức này, gợi ý khi bạn quay lại mà cache đã hết hạn (mặc định 100000) |
| `dashboard_port` | mặc định 8765 |
| `db` | đường dẫn file DB (mặc định `~/.local/share/agent_tasks/tasks.db`) |

### Hook làm gì

SessionStart (nạp quy tắc + trạng thái task của project + plan nên replan, tự bật dashboard) · UserPromptSubmit (nhắc task đang giữ; phiên nặng mà cache đã hết hạn) ·
PostToolUse (gắn task ↔ phiên, gắn lượt chạy liên tục ↔ phiên; phiên nặng khi vừa xong task) · Stop/SubagentStop (chặn dừng khi task in_progress chưa cập nhật trong lượt; phiên đang **chạy liên tục** mà plan còn task agent sẵn sàng thì chặn dừng để làm tiếp) ·
SessionEnd (task dở → paused).

### Gợi ý dọn phiên nặng

Trong phiên dài, mỗi lượt gọi đều đọc lại toàn bộ context, nên lúc vừa xong task là lúc rẻ nhất để bắt đầu lại: tiến độ đã nằm
trong DB, phiên mới nhận tiếp được task kế. Khi xong task (hoặc dừng chạy liên tục) ở phiên nặng, hook nhắc agent gợi ý bạn
`/clear` hoặc mở phiên mới, kèm câu để dán như "làm tiếp T13 của plan P5". Đây chỉ là gợi ý, bạn là người quyết định. Hook
đọc độ lớn context từ cuối transcript của phiên, nhắc một lần và chỉ nhắc lại khi tăng thêm 50k token; im lặng khi đang chạy
liên tục, trong subagent và khi phiên còn giữ task in_progress. Chỉ có ở Claude Code; với Codex thì skill mang cùng lời khuyên.

### Chạy liên tục (autopilot)

Nói với agent "chạy liên tục plan P3" (kèm việc được phép làm không cần hỏi, vd. "được commit + push, không deploy").
Agent gọi `autopilot(action="start", plan_id, allow)` rồi làm lần lượt mọi task agent sẵn sàng, không dừng hỏi giữa các task;
task bị chặn thì đánh `blocked` và làm task khác. Agent chỉ dừng ở điểm cần người — hết task agent làm được, cần xác
nhận hành động khó đảo ngược/ra bên ngoài ngoài phạm vi `allow`, cần quyết định hoặc đăng nhập/thao tác tay — và gọi
`autopilot(action="stop", reason)`. Hook Stop ép điều này; `autopilot(action="status")` xem các lượt đang bật. Codex (không có hook) chỉ
dựa vào gợi ý `autopilot` trong kết quả `task_finish`.

### Replan (rà soát plan đã chạy lâu)

Plan chạy vài tuần thì lệch dần: có task mới, bối cảnh cũ đi, task nằm blocked/paused lâu. Nói "replan P5"
(hoặc "rà soát các plan"). Agent sẽ:

1. gọi `plan_review` (chỉ đọc) → danh sách phát hiện xếp theo mức ảnh hưởng (bao nhiêu task chưa đóng phải chờ,
   tính cả liên plan): plan hết task mà chưa đóng, task kẹt lâu và chuỗi kẹt theo, việc quá hạn, plan trùng hoặc bị plan
   mới thay hướng, plan ngủ, bối cảnh cũ, lệch ưu tiên, task nên chia;
2. đọc lại tài liệu nguồn + git log để cập nhật bối cảnh;
3. đề xuất thay đổi và **chờ bạn chốt**;
4. áp dụng phần đã chốt bằng một `task_batch(atomic=true, replan={plan_id, rationale})` — có thao tác cấu trúc
   `split` (chia task: tách phần làm được khỏi phần đang chờ), `merge` (gộp task trùng), `move` (chuyển sang plan khác),
   `supersede` (plan cũ được plan mới thay) — và ghi lịch sử replan (trước/sau từng task), xem ở drawer plan.

Việc chờ được ghi rõ thay vì để `paused` vô thời hạn: task chờ khách → `blocked_on="external"` + `follow_up="+3d"`
(im lặng tới ngày nhắc lại rồi mới lên *Cần chú ý*); việc "mai kiểm lại" → `wake="+1d"` (tự về hàng chờ đúng hẹn).
Plan cố ý hoãn → `status="on_hold"`. Drawer plan trên dashboard có nút **Rà soát plan** cho cùng danh sách phát hiện.

### Ghi chú

- Test: `python -m unittest discover -s tests` (thư viện chuẩn, DB SQLite tạm).
- Đổi chỗ thư mục code ⇒ chạy lại `install.py` (đường dẫn hook/MCP/skill là tuyệt đối). Sửa code thì không cần.
- DB là riêng từng máy. Chuyển máy: copy `~/.local/share/agent_tasks/tasks.db` khi không có phiên Claude nào chạy.
- Nhiều project dùng chung một DB/dashboard; plan và task mang tên project (`repo`) để lọc.
- Quản lý project qua MCP: `project_list`, `project_add` (gắn tên cho thư mục; `marker=true` ghi `.agent_tasks.json`), `project_rename` (đổi tên cả plan/task cũ + config/marker; `merge=true` để gộp), `plan_update(repo=…)` chuyển một plan sang project khác; `project_info` / `project_update` (mô tả, `add_path` / `remove_path` — một project có thể có nhiều đường dẫn) / `project_install` (khai báo đường dẫn + cài lại hook/MCP khi thiếu; repo tự tắt hook/MCP thì chỉ báo); `system_info` = phiên bản, MCP, hook, DB, config.
- Dashboard: nút ⚙ (bên trái EN/VI) mở trang Hệ thống, chấm màu = sức khoẻ; ⓘ cạnh tên project mở drawer project (mô tả, đường dẫn, hook/MCP đã áp dụng ở đó chưa).
- Gỡ: `python3 install.py uninstall` (giữ config + DB). Bỏ một project: `install.py remove <path>` hoặc xoá `.agent_tasks.json`.
- Chạy dashboard ở foreground (để gỡ lỗi): `uv run --project . agent-tasks-dashboard`; log ở `dashboard.log` trong thư mục dữ liệu.
