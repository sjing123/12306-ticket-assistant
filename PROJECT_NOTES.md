# 12306 抢票工具 · 项目备忘

## 路径

- 源码主目录：`C:\Users\sj070\WorkBuddy\2026-12-12-23-59-46\ticket12306`
- 便携版构建工作区：`C:\Users\sj070\Documents\deepseek-harness\default-workspace\portable_build`
- 构建用 PyInstaller：`C:\Users\sj070\Documents\deepseek-harness\default-workspace\.build_tools`（通过 `PYTHONPATH` 使用，系统 Python 3.10.9）

## 快速检查与完整测试

```powershell
& "$env:ProgramFiles\PowerShell\7\pwsh.exe" -NoProfile -Command '$env:PYTHONIOENCODING="utf-8"; python -m py_compile app.py main.py engine.py settings.py; python -B -m unittest tests.test_account_tasks tests.test_domain_settings tests.test_account_isolation -v'
```

交付前完整离线测试（全部模拟网络，不访问 12306）：

```powershell
& "$env:ProgramFiles\PowerShell\7\pwsh.exe" -NoProfile -Command '$env:PYTHONIOENCODING="utf-8"; python -B -m unittest discover -s tests -p "test_*.py"'
```

## 重新打包便携版

```powershell
& "$env:ProgramFiles\PowerShell\7\pwsh.exe" -NoProfile -Command '
$env:PYTHONPATH="C:\Users\sj070\Documents\deepseek-harness\default-workspace\.build_tools"
$root="C:\Users\sj070\Documents\deepseek-harness\default-workspace\portable_build"
python -m PyInstaller --noconfirm --clean --distpath "$root\dist_onedir_new" --workpath "$root\work_onedir_new" "$root\spec_onedir\12306抢票工具.spec"
'
```

- 仅依赖变化或构建异常时才需要 `--clean`；日常重打可去掉以复用缓存。
- 新产物在 `portable_build\release\12306抢票工具_便携版`，发布 zip 同步到 `dist\12306抢票工具_便携版.zip`。
- 便携版不应包含 `cache\accounts`、Cookie、订单库或日志；只保留站名缓存 `cache\stations.json` 和默认配置。
- 发布前核对 zip 顶层是 `12306抢票工具_便携版/`，避免多套一层 `release/`。

## 账号隔离实现

- 12306 账号唯一标识来自 `https://kyfw.12306.cn/otn/modifyUser/initQueryUserInfoApi` 的 `data.userDTO.user_id`。
- 本地只存 `sha256("12306-user-id:" + user_id)` 指纹于 `cache/accounts/<name>.identity.json`，不保存原始 ID 或 Cookie。
- 旧 Cookie 身份读取失败时会先尝试 `/passport/web/auth/uamtk-static` 续票据；仍失效才返回 None。
- 保存入口：`login_qr.save_logged_in_account`。同 12306 账号绑定多个本地名、或同一本地名改绑他人都会被拦截。
- 旧版有效重复缓存由 `credentials.quarantine_duplicate_accounts` 自动保留一份，其余归档到 `cache/accounts/_archived/`。

## 按账号分配不同行程

- 配置：`targets[].accounts: ["本地账号名"]`；使用该模式时每个 target 都要写 `accounts`，每个账号只能出现一次。未写 `accounts` 的旧配置仍按目标顺序执行。
- 共享引擎：`engine.group_jobs_by_target` 按完整 `TripTarget` 分组；`engine.TaskCoordinator` 为每个行程组创建一个 `Competition`，组内共享成功停止/提交闸门，组间独立。
- 桌面端：账号行提供「绑定当前行程」「载入」「重新绑定当前」「解除绑定」，绑定快照保存在 `cache/ui_preferences.json` 的 `account_targets`。
- 未绑定账号使用主界面当前行程；轮询间隔、开售节奏由主界面统一控制。
- 测试入口：`tests/test_account_tasks.py`，覆盖配置校验、任务生成、调度分组、快照构建与持久化。

## 任务状态、成功策略与通知

- 桌面端「④ 任务状态」按账号显示当前状态、最近信息和更新时间；`TaskCoordinator.on_status`/`Competition.on_status`/`AccountRunner._emit_status` 传递状态，`stop_job(job_id)` 只停止一个账号。
- 成功策略：`group`（同完整行程内成功停止）、`all`（任一成功停止全部）、`none`（不自动停止）。CLI 配置在 `runtime.success_policy`。
- 订单上限：`runtime.max_orders`（0=不限）。`CommitGate(enabled, max_orders)` 与 `CompositeCommitGate` 组合组内闸门和全局预算闸门，达到上限后停止全部账号继续确认；待核对时全局预算闸门也会阻断全部账号。
- 通知：`Competition._notify_outcome` 发送登录失效/待核对/达到上限/异常；`AccountRunner._notify_order_success` 带行程与乘车人数，并通过 `AsyncNotifier.send_after` 安排约 20/10/5 分钟付款提醒；`TaskCoordinator._notify_summary` 在多账号结束时发送汇总。
- 测试入口：`tests/test_task_controls_notify.py`，覆盖全局闸门、策略映射、通知文本、延迟通知、配置与偏好迁移。
