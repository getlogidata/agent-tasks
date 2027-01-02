---
name: agent-tasks
description: Quy trình bắt buộc quản lý task qua MCP agent_tasks (mọi project đã bật agent_tasks — có khối [agent_tasks] đầu phiên) — lập plan từ research/plan thành task có phụ thuộc/task con/scope, chọn task chạy song song, nhận task, báo tiến độ ở mốc, kết thúc task, giao subagent, báo cáo; xem/tạo/đổi tên project, chuyển plan sang project khác. Dùng khi có plan/research cần triển khai, khi user nói "lên task", "chia task", "chạy song song", "chạy liên tục", "chạy hết plan", "autopilot", "làm task T..", "báo cáo tiến độ", "task nào tiếp", "replan", "rà soát plan", "plan cũ rồi", "dọn plan", "task kẹt lâu", "rà soát hôm nay", "hôm nay cần làm gì", "lên list việc hôm nay", "rà soát tình trạng các project", "review today", hoặc trước khi bắt đầu sửa code thuộc một plan. Cũng dùng khi user nói "update version agent-tasks", "update/upgrade/cập nhật/nâng cấp agent-tasks" — đó là NÂNG CẤP PHẦN MỀM (gọi upgrade_software), không phải cập nhật trạng thái task.
---

# agent-tasks

Sổ điều phối chung cho mọi phiên Claude (nhiều terminal, worktree, subagent). Dashboard: http://127.0.0.1:8765 (cổng theo config); user nói "mở dashboard" → gọi `dashboard_open` rồi đưa url.
`repo` của plan = tên project trong khối [agent_tasks] đầu phiên. Không có khối đó (Codex, hoặc hook chưa chạy) → dùng
tên thư mục gốc của repo (gốc git), cũng là giá trị mặc định khi bỏ trống `repo`.

## 0. "Update agent-tasks" = nâng cấp phần mềm, KHÔNG phải cập nhật task

| User nói | Nghĩa | Làm |
|---|---|---|
| "**update version agent-tasks**", "update / upgrade / cập nhật / nâng cấp **agent-tasks**", "cài bản mới agent-tasks", "pull agent-tasks mới" | Nâng cấp phần mềm | `upgrade_software` → báo kết quả. `reloaded=true` ⇒ tool mới dùng được ngay; không có `reloaded` / `reloaded=false` ⇒ nhắc user `/mcp` → Reconnect `agent_tasks` (hoặc mở phiên mới). Không đụng task nào |
| "cập nhật **task T12**", "update tiến độ", "cập nhật trạng thái", "báo cáo task" | Trạng thái task | `task_progress` / `task_finish` / `task_update(status=…)` / `report` (nhiều task ⇒ `task_batch`) |

Dấu hiệu: có tên phần mềm `agent-tasks` (có gạch nối) và không kèm mã task/plan ⇒ nâng cấp. Không chắc ⇒ hỏi 1 câu.
Không có tool `upgrade_software` (bản cũ) ⇒ chạy `python3 <thư mục repo agent-tasks>/install.py update`.

### Tool nhắc trong skill nhưng phiên chưa có

Skill có thể mới hơn MCP server của phiên (skill cập nhật ngay khi cài lại, MCP server chỉ nạp lúc kết nối).
Bất kỳ tool agent_tasks nào skill nhắc tới mà ToolSearch không tìm thấy / gọi báo không có tool ⇒ **dừng thao tác đó,
KHÔNG làm vòng (sửa DB, config.json, file của agent-tasks bằng tay)**, báo user 1 câu:
"MCP agent_tasks trong phiên này là bản cũ, chưa có `<tên tool>` — gõ `/mcp` → chọn `agent_tasks` → Reconnect (hoặc
mở phiên mới), rồi bảo tôi làm lại." Reconnect rồi vẫn thiếu ⇒ máy đang ở bản cũ: gọi `upgrade_software` rồi thử lại.

## 1. Lập plan (từ research / plan / spec)

1. `plan_list` / `task_list` — tránh tạo trùng.
2. Đọc tài liệu nguồn, chia task theo nguyên tắc:
   - Mỗi task lá ≤ ~1–2 giờ làm, có `acceptance` kiểm được (lệnh test, số liệu, file).
   - `depends_on` chỉ khi thật sự cần kết quả task trước (càng ít càng song song được).
   - `scope` = file/thư mục sẽ sửa. Hai task trùng scope không chạy cùng lúc (tool tự tránh).
   - Task lớn → task cha + task con (`parent`). Phụ thuộc của task cha áp cho mọi task con.
   - `priority` 1 = đường găng / chặn người khác.
   - `assignee`: `"agent"` (mặc định, 🤖 AI Agent làm) hoặc `"human"` (👤 Người làm — việc agent không tự làm được:
     duyệt, đăng nhập/cấp quyền, quyết định, thao tác tay trên giao diện…). Agent không nhận task `human`
     (`task_next` bỏ qua, `task_start` từ chối); khi Người làm xong, họ đánh dấu xong trên dashboard.
   - `due` = hạn chót (`"YYYY-MM-DD"`, `"YYYY-MM-DD HH:MM"` hoặc `"DD/MM"`; chỉ ngày = hết ngày đó, giờ VN) — chỉ đặt khi
     user/tài liệu nêu hạn, không tự bịa. Task con không có hạn riêng thì theo hạn task cha. Hạn đang ghi trong tiêu đề
     ("hạn 25/12", "trước 18/12") → chuyển sang `task_update(due=…)` khi động tới task đó. Quá hạn tự lên mục Cần chú ý.
   - `start` = ngày bắt đầu dự kiến (cùng định dạng `due`; chỉ ngày = 00:00) — đặt khi plan/lịch có mốc bắt đầu, để
     Gantt vẽ đoạn kế hoạch `start → due`. Không có thì task chưa bắt đầu chỉ hiện ◆ hạn. Sửa bằng `task_update(start=…)`.
   - `docs` = tài liệu sinh ra task hoặc liên đới (spec, plan, research, issue, link) để rà soát lại khi cần —
     đường dẫn tương đối theo gốc repo hoặc URL. `source` của plan tự hiện kèm, không cần lặp lại.
3. `plan_create(title, goal, context, source=<đường dẫn tài liệu>, docs=[...], repo, tasks=[...])` một lần.
   Thông tin plan hiện ở drawer **Chi tiết plan** trên dashboard — điền đủ để người xem hiểu mà không mở file:
   - `goal` = mục tiêu / kết quả mong muốn, 1–3 câu.
   - `context` = bối cảnh: vì sao làm, hiện trạng, ràng buộc, quyết định đã chốt (ngắn, xuống dòng được).
   - `docs` = tài liệu liên quan của cả plan (file .md, thư mục kết thúc bằng `/`, link) — ngoài `source`.
   Plan cũ thiếu thông tin / có quyết định mới → `plan_update(plan_id, goal=…, context=…, add_docs=[…])`; xem lại bằng `plan_get`.
4. Báo user ngắn: số task, các đợt song song (`waves`), đợt đầu nên giao.

## 1b. Project (nhóm plan theo `repo`)

Tên project lấy theo: `.agent_tasks.json` (`name`) → `config.projects[].name` → tên thư mục gốc git; được ghi cứng vào
`repo` của plan/task lúc tạo.

| User nói | Làm |
|---|---|
| "có những project nào", "liệt kê project" | `project_list` |
| "tạo project X cho thư mục …", "đặt tên project …" | `project_add(name, path)` (`marker=true` nếu muốn ghi `.agent_tasks.json` để commit cho cả team) |
| "đổi tên project A thành B" | `project_rename(old, new)` — đổi cả plan/task cũ + config/marker. Trùng tên có sẵn ⇒ hỏi user có gộp không rồi `merge=true` |
| "chuyển plan P3 sang project X" | `plan_update(plan_id, repo="X")` (task của plan đi theo) |
| "chi tiết / cấu hình project X", "project X đã cài hook chưa" | `project_info(name)` — mô tả + từng đường dẫn kèm `state` (ok · global_missing · disabled · claimed · undeclared · missing) |
| "mô tả project X là …" | `project_update(name, description=…)` |
| "thêm đường dẫn … cho project X" (worktree ngoài repo, monorepo, repo tách) | `project_update(name, add_path=…)`; bỏ: `project_update(name, remove_path=…)` |
| "cài / sửa agent-tasks cho project X", "bật hook cho thư mục …" | `project_install(name, paths=[…], dry_run=true)` → báo user việc sẽ làm → chạy lại không `dry_run`. Repo tự tắt hook/MCP chỉ nằm trong `warnings`: báo user, KHÔNG tự sửa file của repo |
| "tình trạng agent-tasks", "version, DB, MCP thế nào" | `system_info()` |

`project_add` trên thư mục đã có tên chỉ đổi tên cho plan tạo SAU; muốn đổi cả plan cũ ⇒ `project_rename`.

## 2. Thực thi một task

```
task_next            → chỉ chọn trong parallel_batch
task_start(T)        → TRƯỚC khi sửa bất kỳ file nào; lỗi "đang do X làm"/"còn chờ" ⇒ chọn task khác, không force
task_progress(T, msg, percent, milestone=true)  ở mỗi mốc: xong phân tích · xong code · test pass/fail · commit · MR · deploy
task_finish(T, status, summary, outputs)
```

- `summary` phải có: làm gì, bằng chứng (test/số liệu), việc còn lại / bước tiếp.
- `done` chỉ khi đạt acceptance. Chưa đạt ⇒ `failed` (lỗi) / `blocked` (chờ người khác — ghi chờ ai, câu hỏi gì) / `paused` (dừng giữa chừng).
- Chờ khách / bên ngoài ⇒ `task_finish(blocked, …, blocked_on="external", follow_up="+3d")`: trước ngày nhắc lại mục Cần
  chú ý im lặng, tới ngày thì hiện "đến ngày nhắc lại". Việc **theo dõi / xác minh sau N giờ/ngày** (DAG chạy ổn 2–3 ngày,
  lượt 07:00 hôm sau…) ⇒ `task_finish(paused, …, wake="+1d")`: task tự về hàng chờ đúng hẹn. Đừng `paused` vô thời hạn.
  Nhận `"+2d"` · `"+12h"` · `"YYYY-MM-DD [HH:MM]"`; sửa / xoá bằng `task_update(follow_up=…, wake=…)` (`""` = xoá).
- `blocked`/`failed` ⇒ thêm `why` (tại sao — 1 câu, người không đọc code vẫn hiểu) và `action` (cần làm gì / phương án
  cần chốt A·B) → hiện ở mục **Cần chú ý** theo khung Cái gì? · Tại sao? · Cần làm gì?. Mục tự đóng khi task đổi trạng thái.
- Cần user quyết mà không chặn task ⇒ `alert_raise(what, why, action, task_id)`; đã chốt/hết hiệu lực ⇒ `alert_resolve(id, resolution)`.
- Phát hiện ảnh hưởng task khác ⇒ `task_note` vào task đó, hoặc `task_add`/`task_update` (thêm phụ thuộc).
- Điều phối tay (mở lại · huỷ · chặn · trả về hàng chờ một task) ⇒ `task_update(task_id, status=…, reason=…)`.
  Đóng / mở lại cả plan ⇒ `plan_update(plan_id, status="closed"|"active")`.
- Hook Stop chặn kết thúc lượt nếu task bạn giữ còn `in_progress` mà lượt này chưa cập nhật.

### Xem chi tiết nhiều task một lần — `task_get(task_ids=[…])`

Cần đọc ≥2 task ⇒ một lần `task_get(task_ids=["T12","T13"])`, không gọi lặp. Tối đa 10 task/lần, phần dư nằm ở
`remaining`; mã sai nằm ở `errors`. Mặc định 5 sự kiện/task, cần nhiều hơn thì thêm `events=30`.

### Cập nhật nhiều task một lần — `task_batch`

Động tới ≥ 2 task (dời hạn cả loạt, huỷ/mở lại nhiều task, đóng các task đã làm xong, ghi chú hàng loạt) ⇒ **một**
lần `task_batch`, không gọi lặp từng tool:

```
task_batch(ops=[
  {"op": "update",     "task_ids": ["T12", "T13", "T14"], "due": "2026-12-20"},
  {"op": "set_status", "task_ids": ["T20", "T21"], "status": "cancelled", "reason": "bỏ theo quyết định 10/12"},
  {"op": "finish",     "task_id": "T15", "status": "done", "summary": "…", "outputs": ["abc123"]},
  {"op": "note",       "task_id": "T16", "message": "T15 đổi schema, cần rà lại"}
], atomic=false)
```

- `op`: `update` · `set_status` · `finish` · `progress` · `note` · `start` — trường giống tool đơn tương ứng.
- `task_ids` = áp cùng thao tác cho nhiều task; lệnh chạy theo thứ tự (start → progress → finish cùng task được).
- `atomic=false` (mặc định): lệnh lỗi bỏ qua, phần còn lại vẫn ghi — đọc `results[].ok/error`.
  `atomic=true`: một lỗi ⇒ không ghi gì (dùng khi các thay đổi phải đi cùng nhau).
- Op sai / trường lạ bị từ chối trước khi ghi bất cứ gì. `unlocked` gộp từ mọi `finish(done)`.
- Thao tác cấu trúc `split` · `merge` · `move` · `supersede` — xem mục 2c.

## 2c. Replan — rà soát plan đã chạy lâu

User nói "**replan** P5", "rà soát các plan", "plan cũ rồi", "dọn plan", "task này kẹt lâu quá", hoặc đầu phiên có nhắc
"P5 chưa rà soát N ngày" ⇒ (KHÔNG tự áp dụng thay đổi trước khi user chốt):

1. **Chẩn đoán**: `plan_review(plan_id)` (một plan) · `plan_review(repo=…)` (cả project) · `plan_review()` (mọi plan).
   `findings` sắp theo `impact` (số task chưa đóng phải chờ, tính cả liên plan). Loại:
   `plan_empty` · `stuck` (+`chain`) · `chain_blocked` · `overdue` · `overlap` (plan trùng / bị plan mới thay) ·
   `plan_dormant` · `context_stale` · `priority_drift` · `split_candidate` · `parent_open`.
2. **Cập nhật bối cảnh** cho plan có `context_stale` / `plan_dormant` / `overlap`: đọc lại `source` + `docs`,
   `git log` các file trong scope, plan liên quan (`plan_get`), memory/tài liệu dự án. Ghi lại cái đã đổi so với lúc lập plan.
3. **Đề xuất cho user chốt**: một bảng ngắn, mỗi dòng = phát hiện → đề xuất → lý do. Ưu tiên mục impact cao. Gộp mục
   cùng loại (vd. "đóng 8 plan rỗng: P2, P6…"). Việc ra bên ngoài (nhắc khách) là của user ⇒ đề xuất, không tự gửi.
   Câu hỏi chốt tách đoạn riêng; user có thể chốt từng phần.
4. **Áp dụng** phần đã chốt bằng **một** `task_batch(ops=[…], atomic=true, replan={"plan_id": "P5", "rationale": "<user
   chốt gì>"})` — ghi lịch sử replan (trước/sau từng task, xem `plan_get(...).replans`) và đặt `reviewed_at`.
   Đóng plan ⇒ `plan_update(status="closed")`; sửa bối cảnh ⇒ `plan_update(context=…)`;
   rà soát mà không cần đổi gì ⇒ `plan_update(plan_id, reviewed=true)`.
5. Báo user ≤ 6 dòng: đã đổi gì, còn chờ user gì.

Xử lý theo loại:

| Phát hiện | Cách xử lý thường gặp |
|---|---|
| `plan_empty` | `plan_update(status="closed")`; còn việc chưa ghi ⇒ `task_add` trước |
| `stuck` chờ bên ngoài | user nhắc lại bên được chờ; `update` `blocked_on="external"`, `follow_up="+3d"`; tách phần làm được (`split`) để `chain` không kẹt |
| `stuck` việc theo dõi / xác minh | kiểm ngay kết quả rồi `finish(done)`, hoặc `update` `wake="+1d"` |
| `stuck` kẹt kỹ thuật / `split_candidate` | `split` thành phần làm ngay + phần chờ; `downstream_to` = phần mà task sau thật sự cần |
| `overlap` (plan mới thay hướng) | `supersede` plan cũ, `move_open` = task còn cần |
| `overlap` (2 việc khác nhau) | nối `add_depends_on` giữa task liên quan, hoặc `merge` task trùng |
| `overdue` / `priority_drift` | dời `due`, đặt lại `priority`, hoặc huỷ |
| Báo sai / user chốt "không sao" | `plan_update(plan_id, reviewed=true)` → ẩn `plan_dormant` / `overlap` của plan đó trong `review_after_days`, tự hiện lại khi có diễn biến mới |
| Plan cố ý hoãn | `plan_update(plan_id, status="on_hold")`: task không vào `task_next`, không bị rà soát/nhắc; mở lại bằng `status="active"` |

```
task_batch(atomic=true, replan={"plan_id": "P5", "rationale": "user chốt 23/12: tách phần chờ CK, đóng P9"}, ops=[
  {"op": "split", "task_id": "T85", "downstream_to": "now", "parts": [
     {"key": "now",  "title": "Chuẩn bị Sheet + phần đã rõ"},
     {"key": "wait", "title": "Thu câu trả lời 7 mục từ CK", "assignee": "human",
      "blocked_reason": "chờ CK trả lời", "blocked_on": "external", "follow_up": "+3d"}]},
  {"op": "merge",     "task_id": "T40", "into": "T41", "reason": "trùng việc"},
  {"op": "move",      "task_id": "T50", "plan_id": "P33"},
  {"op": "supersede", "plan_id": "P9", "by": "P32", "move_open": ["T91"], "reason": "đổi sang pull API"},
  {"op": "update",    "task_id": "T76", "wake": "+1d"}
])
```

- `split`: task gốc thành task cha của các phần (kế thừa scope/priority/assignee nếu không ghi); phần có
  `blocked_reason` được tạo sẵn ở trạng thái blocked. Task đang `in_progress` không chia / gộp / chuyển được.
- `merge`: chỉ gộp task lá; phụ thuộc và task đang chờ chuyển sang `into`, task bị gộp → cancelled.
- `supersede`: cấp plan (không cần `task_id`); `move_open=true` = chuyển mọi task mở, danh sách = chỉ những task đó,
  còn lại huỷ; plan cũ đóng + ghi `superseded_by`.

## 2d. Rà soát hôm nay — đầu ngày, lên danh sách việc cần làm

User nói "**rà soát hôm nay**", "hôm nay cần làm gì", "lên list việc hôm nay", "rà soát tình trạng các project", "review
today" (dashboard có nút **Rà soát hôm nay** gửi đúng câu này) ⇒ không tự đổi task nào trước khi user chốt. Khác mục 2c:
đây là việc của **hôm nay** trên mọi project; 2c là chỉnh lại cấu trúc một plan đã chạy lâu.

1. **Lấy danh sách**: `today()` (mọi project) hoặc `today(repo="X")`. Đây là đúng danh sách trên dashboard — KHÔNG tự
   dựng danh sách khác từ `plan_list` / `task_list`.
2. **Đối chiếu thực tế** (chỉ đọc), ưu tiên `urgent`, `decisions`, rồi `waiting` cao; tối đa ~10 mục: `task_get(task_ids=[…])` xem
   acceptance + diễn biến cuối; `git log` ở `projects[].path` theo scope từ `last_update` tới nay; file/tài liệu ở
   `docs`. Tìm: đã làm xong mà chưa đánh dấu · hạn không còn đúng · điều kiện chặn đã hết · không còn cần. Việc diễn ra
   ngoài máy (khách trả lời chưa, đã họp chưa) ⇒ không đoán, đưa vào câu hỏi cho user.
3. **Trả lời user**, ngắn, đúng thứ tự này:
   - **Hôm nay nên làm** — tối đa 7 việc, xếp theo mức gấp + số task đang chờ; mỗi dòng: mã, việc, vì sao hôm nay, ai làm
     (user / agent). Còn lại chỉ nêu số lượng.
   - **Đề xuất cập nhật** — bảng: task → đổi gì → bằng chứng (commit, file…). Không có bằng chứng thì không đề xuất đóng.
   - **Cần bạn trả lời** — các câu hỏi, tách đoạn riêng ở cuối.
4. User chốt (có thể từng phần) ⇒ ghi bằng **một** `task_batch`: `finish` (done, summary = bằng chứng) · `update`
   (`due`, `follow_up="+3d"`, `priority`) · `set_status`. Mục cần chốt đã xong ⇒ `alert_resolve`; việc mới ⇒ `task_add`.
   Dashboard tự đổi theo sau vài giây.
5. Báo lại ≤ 4 dòng: đã đổi gì, việc đầu tiên nên làm. User bảo làm luôn ⇒ mục 2.

## 2b. Chạy liên tục (autopilot) — làm hết plan, chỉ dừng khi cần người

User nói "**chạy liên tục**", "chạy hết plan P3", "làm tới khi cần tôi", "auto", "autopilot", "đừng dừng mỗi task" ⇒

1. `autopilot(action="start", plan_id, allow=<đúng lời user cho phép, vd. "commit + push main; không deploy">)` → nhớ `run_id`.
   Không rõ plan nào ⇒ hỏi 1 câu. User không nói gì về push/deploy ⇒ bỏ trống `allow` (= phải hỏi những việc đó).
2. Vòng lặp, KHÔNG dừng lượt / không hỏi "làm tiếp không?" giữa các task:
   `task_next` → `task_start` → làm + `task_progress` → `task_finish` → đọc `autopilot.next` trong kết quả → task kế.
   Giữa hai task chỉ in 1 dòng ("✓ T12 xong — sang T13"), không tóm tắt dài.
3. **Một task bị chặn không dừng cả plan**: `task_finish(blocked, why, action)` (hoặc tách phần việc tay thành task
   `assignee="human"` bằng `task_add`) rồi làm tiếp task khác còn sẵn sàng.
4. **Chỉ dừng hẳn** khi rơi vào một trong các điểm cần người, VÀ không còn task agent nào làm được mà không phụ thuộc nó:
   - hết task agent sẵn sàng (còn lại là task 👤 Người, chờ task bị chặn, hoặc plan xong);
   - hành động khó đảo ngược / ra bên ngoài **ngoài `allow`**: deploy, push/merge lên nhánh chính, xoá dữ liệu/tài
     nguyên, migration production, gửi mail/tin cho người thật, thanh toán, đổi cấu hình server/DNS/secret;
   - cần user quyết định (phương án A/B ảnh hưởng sản phẩm, chi phí, phạm vi) mà tài liệu/code không trả lời được;
   - cần đăng nhập, cấp quyền, OTP, thao tác tay trên giao diện;
   - task `failed` sau 2 lần sửa không qua, hoặc acceptance không kiểm được;
   - user ngắt / hỏi việc khác.
   Dừng = `task_finish(blocked|paused, why, action)` cho task đang dở → `autopilot(action="stop", reason, run_id)` →
   báo user ≤ 6 dòng: đã xong gì, dừng vì sao, cần user làm/chốt gì (câu hỏi cuối tách đoạn riêng).
5. Hook Stop **chặn dừng lượt** khi phiên đang chạy liên tục mà plan còn task sẵn sàng — thấy lời nhắc đó thì làm tiếp,
   hoặc nếu thật sự cần người thì làm bước 4. (Chặn 1 lần mà lượt sau không động tới task nào ⇒ hook cho dừng.)
   Plan hết task hẳn ⇒ hook tự tắt chế độ; phiên đóng ⇒ tự tắt.
6. User quay lại sau khi xử lý xong điểm dừng ("tiếp đi", "đã duyệt") ⇒ `autopilot(action="start")` lại cùng plan.
   Xem đang bật ở đâu: `autopilot(action="status")` (hoặc `report(plan_id).autopilot`).
7. Muốn nhanh hơn: các task trong `parallel_batch` giao subagent song song (mục 3), agent chính vẫn giữ vòng lặp.

## 2e. Dọn context khi xong task

Hook nhắc "Phiên đang nặng ~Nk token" khi vừa xong task / dừng chạy liên tục, hoặc khi người dùng quay lại mà cache đã hết hạn.
Agent không tự `/clear` được, người dùng là người bấm:

1. Kiểm `summary` vừa ghi: phiên khác đọc `task_get` có làm tiếp được không? Thiếu quyết định, đường dẫn, bước tiếp, hay
   thay đổi chưa commit thì bổ sung bằng `task_note` trước.
2. Cuối câu trả lời, nói 1–2 câu: phiên đang nặng bao nhiêu, nên `/clear` hoặc mở phiên mới, kèm câu để dán:
   `làm tiếp T13 của plan P5`. Có tool `suggestSession` (VSCode) thì gọi để người dùng chỉ cần bấm nút.
   Không tự bắt đầu task kế trong lượt đó, trừ khi người dùng đã bảo làm luôn.
3. Người dùng chọn làm tiếp ở phiên này ⇒ làm, không nhắc lại tới khi hook nhắc lần nữa.

- Lời nhắc "cache hết hạn": yêu cầu mới cần nội dung cũ của phiên ⇒ cứ làm, không nhắc.
- Đang chạy liên tục: hook im lặng, KHÔNG gợi ý `/clear` giữa chừng (phiên đóng là tắt chạy liên tục). Còn nhiều task ⇒ giao
  task cho subagent (mục 3) để phiên chính nhẹ; gợi ý dọn ở điểm dừng.
- Codex không có hook: xong một task dài mà còn task khác ⇒ tự áp dụng bước 1–2 (`/new` thay cho `/clear`).

## 3. Chạy song song

- Nhiều phiên: mỗi phiên `task_next` → `task_start` task khác nhau (claim nguyên tử, không giẫm nhau).
- Subagent: lấy `parallel_batch`, mỗi task một subagent, prompt gồm:
  "Bạn làm task <T> của agent_tasks. Gọi task_start(<T>, agent='sub:<tên>') trước, task_progress ở mốc, task_finish khi xong/lỗi. Chỉ sửa trong scope <scope>."
- Sau mỗi `task_finish(done)`, đọc `unlocked` để giao tiếp đợt sau.

## 4. Báo cáo cho người điều phối

`report(plan_id)` → trả lời user tối đa ~6 dòng: % xong, đang chạy, cần quyết (blocked/failed/paused/im lặng), đợt giao tiếp theo.
