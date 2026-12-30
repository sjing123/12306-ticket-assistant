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

## v1.2.0 界面改版（2026-12-16）

- 样式与小组件集中在 `ui_kit.py`：`Card`、`LogoMark`、`NavItem`、配色常量；业务代码仍在 `app.py`，不改后端状态机与账号隔离逻辑。
- 主窗口由 `_build_ui()` 组装：左侧 `_build_sidebar()` 五页导航，右侧 `_build_header()` 顶部账号操作、
  `_build_action_bar()` 底部固定状态条与主要按钮、`page_host` 承载五个页面（`_pages` 字典）。
- 页面切换入口 `_show_page(key)`（key：trip / people / tasks / log / accounts），会同步标题、副标题、侧栏高亮和“小提示”。
- 任务统计在 `_refresh_task_summary()` 中更新 `metric_vars`；`_on_task_status()` 按状态给 Treeview 行设置标签。
- 运行策略变量（`interval_var`、`success_policy_var`、`max_orders_var`）现在在任务进度页创建，变量名与偏好保存格式未变。
- 预览与开售弹窗先预留底部操作区，再让表格/卡片填充；改弹窗时保持这个 pack 顺序，避免底部按钮被挤出可见区。
- 本地界面冒烟脚本在 `tmp/ui_smoke.py`（不入库）：离线实例化 App、切换五页、验证折叠、任务标签、复制日志和三个弹窗。
- 交付前离线回归：130 个 unittest 全绿 + `tmp/ui_smoke.py` 输出 `UI smoke checks passed` + 五页及弹窗截图人工检查。

## v1.2.1 受控站点替换（2026-12-16）

- 规则集中在 `station_rules.py`：`StationAliasRules`、`parse_station_aliases`、`station_choices`、`BUILTIN_STATION_ALIASES`。内置白名单只包含长沙的出发端/到达端 -> 长沙南；邵阳没有任何别名，禁止推断邵阳北。
- `domain.RouteOption` 表示实际到发站组合；`TripTarget.from_options` / `to_options` 由 `settings.resolve_station_codes` 和 `app._build_target` 填充；`TripTarget.route_options()` 按“原站优先 -> 单端备选 -> 双端备选”排序。
- `engine._poll_loop` 串行尝试 `route_options`，当前组合无候选才继续下一组；`query.ticket_matches_route` 对余票行的 `from_code` / `to_code` 做严格校验，异常返回的邵阳北行会被丢弃。
- `engine._execute_order(..., route=...)` 必须用实际命中的站点名提交 `submitOrderRequest`；成功通知、日志、任务最近信息都写实际站点。新增地址时不要只改 `TripTarget.from_station` 而不传 route。
- `config.yaml` 顶层可选 `station_aliases`，按 `站点 -> {departure: [...], arrival: [...]}` 配置，和内置默认合并；`[]` 关闭该端点的内置替换。桌面端在 `App.__init__` 读取并传 `self.station_alias_rules`，行程卡片实时显示生效白名单。
- 预览 `_preview_worker` 与引擎同序尝试组合，并给每个候选附加 `_route_label`；`PreviewDialog` 增加“实际到发站”列。
- 回归入口：`tests/test_station_aliases.py`（14 个），全量 144 个 unittest；改白名单逻辑后必须同时跑正向长沙→邵阳、反向邵阳→长沙和真实提交参数断言。

## v1.2.2 查票筛选修复（2026-12-16）

- 真实 12306 查询返回按城市组合展开的多条实际站点行：查 CSQ→SYQ 会同时返回 CWQ→SYQ、CWQ→OVQ 等。旧 `ticket_matches_route` 单组过滤 + 第一组有结果就停止，会漏掉同在白名单内的其他站点组合；v1.2.2 改为所有允许组合统一汇总、去重后再 `pick`。
- `engine._poll_loop` 与 `app._preview_worker` 使用同一策略：对 `target.route_options()` 每个组合串行查询，按 `(train_no, train_code, from_code, to_code, start_time, arrive_time, secret_str)` 去重，再以完整 `route_options` 的 `(from_code,to_code)` 集合做白名单过滤；实际命中的 option 从映射取。
- 真实数据验证：CSQ→SYQ / CWQ→SYQ 都返回 39 趟；白名单允许长沙/长沙南出发且到达邵阳，排除所有到 OVQ 的行。此前日志的“已忽略 37 趟（长沙→邵阳）+ 15 趟（长沙南→邵阳）”就是未聚合前的症状。
- `query.candidate_report()` 保留 `list_candidates()` 外部行为并返回过滤漏斗报告（removed counts + 样例 + allowed_types + time windows）。`app._preview_empty_detail()` 将报告转成面向用户的诊断文案，包含“具体时刻不是时段”“未勾选普速/其他”等提示。
- UI：`具体时刻（目标±容差）` / `时间段范围（起止时刻）`；类型标题“可选车次类型（T/Z/K 属普速/其他）”旁增“全选”按钮（`_select_all_train_types`）。
- 用户实例排查要点：`ui_preferences.json` 可能是 `time_mode=exact, depart_at=06:55, arrive_at=08:13, tolerances=0, train_types=[GC,D]`；T6247 06:55–08:13 属于 OTHER，必须勾选普速/其他，或改用时间段范围。
- v1.2.2 回归：新增 6 个测试（站点行聚合去重（含不同 secret_str 的重复行取匹配查询副本）、主/备选同时有票时仍比较全部站点、类型/时间/席位诊断、空结果提示文本），全量 150 个 unittest；UI 冒烟检查包含“全选”按钮动作与时间提示。

## 发布声明与 SmartScreen 提示（2026-12-16）

- 便携版 EXE 目前无代码签名，Windows SmartScreen 会以“无法识别的应用”拦截。该提示是 Windows 对未签名/低信誉发布者的系统行为，修改程序代码或重新打包不会消除，签名后首版也仍可能提示。
- 每次发布：在最终构建产物上计算 ZIP 的 SHA-256，并写入对应 Release 正文与 `.github/RELEASE_NOTES_TEMPLATE.md` 要求的“下载文件校验”；签名后不要改 EXE，也不要再重新压缩出不同字节。
- 每个 Release 正文都要包含“Windows SmartScreen 提示”和“使用声明”：只认本仓库 Releases、先校验 SHA-256、确认后再点「更多信息 → 仍要运行」、不要关闭系统防护、校验不符停止使用；非官方、与 12306 无关联、自动下单真实占座、风险自担。
- 仅更新仓库文档或 Release 正文时不需要重建便携版；如更新了随包文档并重新压缩，必须同步更新 Release 附件和校验值。历史 v1.2.2 附件保持原样。

## v1.3.0 就绪预热、固定节奏调度与候补只读引导（2026-12-17）

- `AccountRunner` 新增 `timeline`（`timeline.py:RunTimeline`）。时间线只记事件名、相对开售偏移、阶段耗时和计数，不记 token/Cookie/姓名/订单号；高细节的 `poll_send`/`poll_wait`/`round_routes` 用 DEBUG 级别，但始终保存在 `runner.timeline.events` 供测试断言。
- 开售 `_prepare_sale` 顺序：等到 `sale_epoch - lead - warmup_lead` → `ServerClock.sync(samples=1~3)` → `_warmup_sale` → 等到 `sale_epoch - lead` 开始查票。`warmup_lead=max(30, 5+4*会话background_interval)`；默认会话 background=2.4 时预热提前 30 秒，开售冲刺间隔设得较大时自动提前。开售会话的 background 上限收紧为 `min(poll_interval*0.6, max(2.4, sale_interval*0.6))`，避免普通监控的较长轮询间隔拖慢预热/校时；主循环仍按自己的低速节奏等待。预热只读：`discover_query_path`、`query_unfinished_ids`、`login_qr.contact_names`；后两者失败只告警。不要把候补提交或支付接口接进预热。
- `ServerClock.sync(samples=N)` 取 RTT 最小样本；`Date` 只有整秒，估算 `offset = DateEpoch + 0.5 - (t0+t1)/2`，`uncertainty = rtt/2 + 0.5`。旧 `sync(sess)` 默认 samples=1，测试 FakeClock 需接受 `samples` 关键字。
- `_warmup_sale` 取到的 `_prefetched_baseline` 只供 `_execute_order` 第一次使用；消费后清空，重试/下次命中必须现场 `query_unfinished_ids`。不要把它持久化为跨次运行基线。
- 轮询等待：`_poll_period()` 给目标周期（普通/冲刺）；主循环以 `sess.last_send_monotonic`（无则 round_started）为首发锚点，`_schedule_wait` 计算 `period - 已耗时`，开售前若会跨过边界则改为等待到 `sale_epoch`。异常退避不走周期抵扣，仍从错误时刻起等满。`_poll_delay()` 仅保留兼容测试语义。
- 会话在 `throttle()` 中记录 `last_send_monotonic`；任何固定节奏都不能突破 RailSession 串行节流和冲刺 3 秒下限。
- `query.py:RouteTicketCollector`：所有模式统一白名单实际到发站过滤、行去重和匹配站点副本优先。`dedupe_queries=True`（默认，预览/监控）时，前序响应出现过某白名单实际站点对，本轮跳过查该组合；`dedupe_queries=False`（购买/开售/校验）必须逐组合查询，保证备用站点的 `secretStr` 来自匹配组合（见 `test_duplicate_rows_with_different_secret_use_the_matching_query_copy`）。
- `query.py` 新增原始 `seat_status`、`button_text`、`houbu_train_flag`、`houbu_seat_limit` 解析；`seat_waitlist_available` 为保守只读判定：字面“候补”，或 flag=1 + 无票 + 车次席别码存在 + 不在已满名单。`candidate_and_waitlist_report` 只把直接可购放进原 `results`，候补只进第二返回值/`report["waitlist"]`，绝不送入下单。
- 候补引导：桌面 `_preview_worker` 返回 payload 现为 5 元组 `(candidates, error, target, report, waitlist_items)`；`_on_preview_done` 与 `PreviewDialog` 已按此处理。引擎轮询未命中时用同一过滤条件调 `waitlist_candidates`，仅通知/状态提示，节流键为候补签名，不另建自动提交。
- 交易默认节流：`RuntimePolicy.transaction_gap=0.3`，`settings.parse_runtime` 缺省也为0.3，配置范围仍0.1–3.0。所有确认前落库、闸门、UNKNOWN 对账保护未改。
- 新增测试：`tests/test_readiness.py`、`tests/test_waitlist.py`、更新 `tests/test_sale_mode.py`。全量离线回归：180 个 unittest 全绿（无需访问 12306）。

## 本地同步规则（长期，2026-12-17 用户确认）

- 用户日常使用的快捷方式 `C:\Users\sj070\DeskBox\脚本\12306抢票工具.lnk` 启动的是 `C:\Users\sj070\WorkBuddy\2026-12-12-23-59-46\ticket12306\启动抢票.vbs` → 同目录 `启动抢票.pyw` → `app.py` 源码版，**不是**“便携版”EXE。
- 以后在 `C:\Users\sj070\Documents\deepseek-harness\default-workspace\12306-ticket-assistant` 完成改动并测试后，必须同时把源码、测试和说明同步到 `C:\Users\sj070\WorkBuddy\2026-12-12-23-59-46\ticket12306`（保留 `.git/.gitignore` 差异不做无谓强制覆盖；同步根目录源码/文档、`tests/`、`.github/`）。
- 同步时不得覆盖或删除 WorkBuddy 目录里的 `config.yaml`、`cache/`（真实账号 Cookie、订单状态、偏好、日志）、`dist/` 及本地私有数据；只清理生成的 `__pycache__`/`.pytest_cache`。
- 同步后核对两边对应文件 SHA-256 一致，并在 WorkBuddy 目录运行完整离线测试。若 WorkBuddy 中旧版 GUI 进程正在运行，不擅自终止（可能正在下单）；提醒用户关闭旧窗口后重新点快捷方式加载新代码。

## v1.3.1 即时成功反馈与按账号乘车人校验（2026-12-17）

- 背景：实测中账号2已于15:55:26成功下单，但旧版只在 `_remaining == 0` 的所有账号结束后才弹最终成功窗；账号1因缺少联系人反复失败且策略为“不自动停止”，导致直到用户停止后才看到成功提示。另用户在一次登录扫描后确认：勾选三位联系人=同一订单三张票。
- 最小修复只改 `app.py` 并新增 `tests/test_app_feedback.py`：`_check_login_worker` 额外保存 `account_contacts[name]`（检查失败/失效为空列表）并由 `_on_login_check_done` 写入 `self.account_contacts`；`_contact_problems_for_jobs(jobs)` 对购买/开售/校验逐账号比较 `job.target.passengers` 与联系人并要求 `account_status == "有效"`，`start()` 在任何任务启动或保存偏好前弹窗阻止；监控模式豁免。
- 即时提示：`_on_job_result` 收到 `OUTCOME_ORDERED` 即调用 `_announce_order_success`，立即更新 `state_var` 并 `messagebox.showinfo`；`_announced_order_runs` 以 `outcome.run_id` 去重，每个订单只弹一次。`_finish_run` 仅更新最终状态；若仍有未提示的旧路径订单才补弹，若有待核对且无未提示成功订单则单独警告。未改成功策略/提交闸门/停止语义。
- WorkBuddy 同步：复制 `app.py` 与 `tests/test_app_feedback.py`，清理其根/tests `__pycache__`，保留 `config.yaml`、`cache/`。主仓库与 WorkBuddy 全量187个离线测试通过。
- 发布：版本 `v1.3.1`；便携包由最终源码重打并上传 GitHub Release。后续如果再次修改，继续按上述同步规则并同步版本说明。

## v1.3.2 开售日期含当天口径、过期警告与未命中诊断（2026-12-18）

- 实测复盘：用户在 2026-12-18 12:13 对 2027-01-01 汉口→宜昌东启动开售抢票，旧默认 `乘车日期−15天` 算出 `sale_at=2026-12-17 12:15:00`（已过约一天），跳过预热/校时多采样只走普通轮询；目标 K3077 11:00→13:07 二等座当时不可订且 `houbu_seat_limit=MO`（候补已满），随后放宽车次仍保留 13:07±15 到达窗，排除了到达 12:51/13:24 的邻车，且出发窗排除了 10:35 车次。程序不是没轮询，而是配置误算+筛选过窄+目标无票。
- 代码：`server_clock.estimate_sale_date(travel_date,presale_days)=travel_date-(days-1)`，非法 days<1 抛错；`sale_start_datetime`、`SaleModeDialog.__init__` 与 `_recalculate_date` 统一复用。`app._sale_expired_notice`/`_format_age_text` 纯函数；过期时红色 `warning_label` 放在操作按钮前方、`_update_plan` 动态显示/隐藏，`_start` 用 `askyesno` 要求确认；无效输入清空旧警告。
- 引擎：`candidate_and_waitlist_report` 现在保留 `not_bookable` 示例；`engine.no_hit_reason_text(report,skip=())` 将 removed/examples 压缩成中文原因；`_poll_loop` 未命中时展示原因与候补提示，优先车次场景本地再做一次 `trains=None` 的相同条件筛选，不增加网络请求；不改变候补只读发送条件、提交闸门、交易状态机。
- 回归：`tests/test_sale_guard.py` 新增6项；`tests/test_sale_mode.py` 期望改为含当天口径。全量193离线测试通过；隔离 demo 截得红色过期警告正常排版，未读取真实界面/缓存。
- 同步：按既定规则将源码/测试/文档同步 WorkBuddy；运行中的旧窗口需关闭重开才加载新代码。本次仅本地改进并同步，未提交、未推送、未发布新 Release。

## v1.3.3 多账号启动隔离（2026-12-18）

- 用户反馈：保存两个账号，其中一个未登录/失效时另一个也抢不了。定位到 v1.3.1 的全局预检 `_contact_problems_for_jobs` 非空即 `return`，以及 `_build_target_for_account` 单个 ValueError 即全局返回；运行时 `Competition._run_wrapper` 本已按账号产出 OUTCOME_AUTH，不设置整组 stop_event，无需改引擎。
- `app._contact_problem_for_job(job)` 单账号校验；`_contact_problems_for_jobs` 保持兼容；新增 `_partition_jobs_for_start(jobs)` 返回可运行任务和跳过列表。`start()` 逐账号尝试构建行程与校验：坏账号收集原因跳过，有效账号继续；状态追加“已跳过账号：…”，日志逐条记录原因且不删除凭证；仅当无可运行任务才弹“没有可运行的账号”。监控模式仍免自动下单校验。
- UI 提示：账号页副标题/说明明确“想用哪个就勾哪个，只想用一个只勾它；一个失效只跳过自己”；未勾选账号不进入 chosen。演示截图确认新文案未溢出。
- 测试：首次误覆盖了已存在的 `tests/test_account_isolation.py`（账号身份唯一性10项），立即从 HEAD 原样恢复，新测试另存 `tests/test_account_start_isolation.py` 7项。主仓库全量 200 项通过，其中含原身份隔离10项与新增7项。
- 发布：版本升至 v1.3.3（一并包含 v1.3.2 开售防误配/诊断与 v1.3.3 多账号隔离）；代码、新测试、文档已同步 WorkBuddy，两边全量 200 项测试通过。提交并推送 main，由最终源码重打 v1.3.3 便携包并发布 GitHub Release；以前的 v1.3.1 仍是历史版本。

## v1.3.19 公开版同步个人版界面稳定性修复（2026-12-24）

- 来源：个人版 v1.34.4 的专属稳定性修复，公开版此前的 monolithic `app.py` 没有这些改动；本次只同步稳定性修复，不搬个人版的登录保活、实验标签、遥测等新功能。
- 懒加载：`_build_ui` 只调用 `_ensure_page("trip")`；`_show_page(key)` 首次访问时构建对应页面；`_ensure_page` 建页后按页补渲染（people→席别+联系人、accounts→账号列表、tasks→任务汇总、log→刷新日志缓冲）。`_reset_task_rows` 自动 `_ensure_page("tasks")`。`_render_seat_list`/`_render_accounts` 在页面未构建时直接返回，`_render_contacts` 把名字存到 `_pending_contact_names` 等 people 页构建时恢复。`_update_controls` 全部用 `getattr` 取按钮，避免懒加载后 `manage_btn` 未定义。
- 事件泵：`_drain_events` 外层 try/except/finally 始终重新 `after(120, ...)`；`_drain_events_once` 负责取队列，单次异常只记日志不中断后续刷新。日志事件先收集，循环结束批量写入。
- 日志：`_append_log_lines` 在非日志页/日志页未构建时写 `_log_buffer`（上限 2000 行），`_flush_log_buffer` 在建页时刷新；`_insert_log_lines` 保留标签着色并把 Text 限制在约 1200 行；新增 `_load_log_file_tail(max_lines=600)`、`_open_log_file`。`App.__init__` 用 `TICKET12306_LOG_DIR` 或默认 `cache/logs` 存为 `self._log_dir`，写日志与读磁盘日志都用它。
- watchdog/generation：`_arm_watchdog`/`_cancel_watchdog`；登录检查、只读查询体检、可选票查询各有 30 秒 async watchdog 与递增 generation；`_on_*_done` 先比对 generation，过期结果直接丢弃，完成时取消 watchdog。可选票预览：`preview_tickets` 新建 `threading.Event` 作为 `_preview_cancel`，worker 在初始化/取路径/每个站对/整理前检查取消并发送 `preview_progress` 事件；`stop()` 在仅预览时置位取消事件、递增 generation、解锁界面；`_preview_done` payload 现在是 6 元组 `(candidates, error, target, report, waitlist_items, generation)`（旧的 5 元组仍兼容，generation 取 None 视为当前代）。
- 回归：`tests/test_lazy_ui.py` 8 项（懒加载启动/任务页自建、联系人恢复、预览超时与过期结果、进度代际、停止取消、登录/体检 watchdog、日志缓冲与磁盘尾读/按钮、事件泵异常自恢复）；公开版全量 `python -B -m unittest discover -s tests -p "test_*.py"` → 222 项通过。`tests/test_preview_multiselect.py` 的销毁步骤同时取消挂起 after，避免测试进程 Tcl 定时器噪声。
- 公开版无登录保活（`_login_keepalive_tick`/`_verify_and_persist_account`/`return_cookie`）功能，故本次不涉及该项；如后续需要同步登录保活，应另立批次连同 `login_qr.verify_cookie(return_cookie=True)` 一起移植并补对应测试。

## v1.4.0 同步个人版近期功能（单实例/同行人护栏/战报/Watchdog 2.0/场景库托盘，2026-12-24）

- 来源：个人版 v1.35.0（单实例+同行人护栏）+ v1.36.0/v1.36.1（战报+一键放宽、Watchdog 2.0、场景库+托盘+预约启动、开售时间下拉）。公开版是单体 `app.py` + 旧版 `engine.py`，按公开版结构适配，不搬运个人版专属的遥测文件、登录保活、实验标签、极速极速探测等。
- 单实例：复制 `single_instance.py`，`app.main()` 获取命名互斥体失败时 `activate_existing_window()` 后 return，成功时 `finally lock.release()`。
- 同行人护栏：复制 `passenger_guard.py`；`domain.RunOutcome` 做尾增加 `train_code/travel_date/depart_time/arrive_time/duration` 与 `battle_report`；公开 `engine.AccountRunner.__init__` 增 keyword-only `conflict_guard=None`，新增 `_journey_fields/_claim_passenger_conflict/_settle_passenger_conflict/_remember_recovered_conflict`；普通命中进入 `_execute_order` 前 claim，finally settle；恢复未决订单登记保守占用；`Competition` 增 `conflict_guard=None` 并由 `TaskCoordinator` 创建共享 `PassengerConflictGuard()` 后逐个注入；`app.py` 的 `start()` 增 `_confirm_startup_conflicts`、`_stop_conflicting_jobs`，`_announce_order_success(linked_stopped=)`/`_on_job_result` 改写迟到 STOPPED 原因。测试 `tests/test_passenger_guard.py`（去掉个人版 MODE_OBSERVE 断言与 telemetry 参数）+ `tests/test_duplicate_guard_ui.py`。
- 轻量战报（公开版无遥测）：`session.RailSession` 增加 `_stats_lock/_request_stats`，`_request` 记录 total/errors/status_200/401/403/429/5xx/other/_rtt_ms，新增 `request_metrics()`（平均/P50/P95/max）；`AccountRunner.__init__` 增 `_run_stats`（rounds/queries/rate_limited/auth_failures/other_errors/last_eligible/last_waitlist/last_removed/risk_events）与 `_request_metrics_snapshot`；`_poll_loop` 记录轮次、查询、异常、末轮漏斗与候补；`_run_impl` finally 关闭会话前快照 request_metrics；`run()` 用 `dataclasses.replace` 挂 `_build_battle_report(outcome)`（结构与个人版 battle_report 输入兼容，boundary_burst 为空）；`battle_report.py` 从个人版复制并去掉 MODE_OBSERVE（`is_sale_like = mode == MODE_SALE or bool(sale_at)`）；`result_card_dialog.py` 用个人版新版；`app.py` 增 `continue_watch/_auto_stop_watch/_apply_relaxations/relax_and_requery`。测试 `tests/test_battle_report.py` 原样通过（7 项）。
- Watchdog 2.0：复制 `background_tasks.py`；公开 `ticket_core/candidate_checkup.py` 复制个人版（progress/cancel/ReadonlyCheckCancelled）；公开 `app.py` 预览/体检/登录检查按个人版模式接 registry + 预算 + 心跳续期 + 超时取消；`_drain_events_once` 增 `candidate_checkup_progress`、`tray_action`；无 keepalive 代码故测试去掉 keepalive 段。`tests/test_watchdog2.py`（12 项，preview/candidate/login + battle action）通过。
- 场景/托盘：复制 `scenario_store.py`、`tray_support.py`、`scenario_dialog.py`；公共版没有 `ui_dialogs.py`，`scenario_dialog.py` 将 `TimePicker` 改为在 `__init__` 内 `from app import TimePicker` 延迟导入避免 app→scenario_dialog→ui_dialogs 循环；`app.py` 末尾 `from scenario_dialog import ScenarioDialog`；trip_head 添加「方案库」按钮；`app.py` 加 `open_scenario_library/_apply_scenario_record/save_scenario/delete_scenario/load_scenario/_schedule_tick/_schedule_log_once/_run_scheduled_scenarios/_hide_to_tray/_on_tray_action`；公开版 `_run_scheduled_scenarios` 将 `auto_mode=="observe"` 映射为 `MODE_WATCH`（公共版无只读观测模式）；`_apply_scenario_record` 不设置公开版 sale_cfg 没有的 turbo_sale；`save_scenario` 复用 `_build_target` 校验且预约抢票要求已选乘车人；`_on_close` 普通关闭先尝试 `_hide_to_tray`，显式退出走原有确认；`_shutdown` 先 `registry.cancel_all()` 与 `tray.stop()`；`_on_close` 在 `_tray_exit_requested` 时保留原逻辑。`tests/test_scenario_tray.py` 适配（TimePicker 改从 app 导入、observe 调度期望 watch）8 项通过。`requirements.txt` 增 pystray/Pillow。
- 版本 v1.4.0；公开版全量 `python -B -m unittest discover -s tests -p 'test_*.py'` → **281 项通过**（222 + 59）；个人版未改动；本批只 `git add` 明确文件，不提交 cache/logs/真实配置。

## v1.4.1 修复个人版与公开版互相阻锁（2026-12-24）

- 现象：用户打开个人版后再双击公开版无窗口出现。原因：v1.4.0 把个人版 `single_instance.py` 原样复制到公开版，两个版本使用同一互斥体 `Local\12306TicketAssistant.Desktop.SingleInstance` 与同一窗口标题「12306 选票助手」；公开版 `main()` 拿锁失败后 `activate_existing_window()` 唤起个人版窗口即退出。这是 bug，不是"设计只允许开一个版本"。
- 修复：公开版 `single_instance.py` 的 `DEFAULT_MUTEX_NAME` 改为 `Local\12306TicketAssistant.Public.Desktop.SingleInstance`、`WINDOW_TITLE` 改为 `12306 选票助手（公开版）`；公开版 `App.title` 同步；公开版托盘 `SystemTray` 传 `title="12306 选票助手（公开版）", name="ticket12306_public"`。个人版保持原互斥体/标题/托盘名不变，以保证旧个人版进程在过渡期仍能被识别为本版本已有实例。这样两版本各自单实例、可并行；重复打开公开版会找到带"公开版"标题的窗口。
- 测试：`tests/test_duplicate_guard_ui.py::SingleInstanceLockTest.test_default_instance_identity_is_public_specific` 断言公开版互斥体名与 legacy 名不同且标题含"公开版"；该模块 11 项通过；全量见 work/public_sync_features_tests_20261224.log。

## v1.4.2 关闭窗口改为弹窗询问（不默认驻留）（2026-12-24）

- 同步个人版 v1.36.2：新增 `close_confirm.py`；公开版 `app.py` 导为 `ask_close_action`，拆出 `_ensure_tray()`（公开版托盘 title/name 仍为「12306 选票助手（公开版）」/`ticket12306_public`），`_hide_to_tray()` 复用；`_on_close()` 非显式退出先 `ask_close_action(self, tray_available=tray is not None)`：cancel→返回保持窗口；tray→隐藏到托盘；exit→继续原有退出确认流程（运行中/临界区/检查中行为不变）。托盘右键退出显式绕过弹窗。
- 测试：`tests/test_scenario_tray.py` 同步个人版新增/调整（patch ask_close_action；三按钮对话框；托盘不可用回退）；模块 10 项通过；VERSION 1.4.2。

## v1.4.3 提效 Phase 0：窗口标题带版本 + dev.py 工具（2026-12-25）

- 公开版 `app.py`：新增 `_read_app_version()`/`APP_VERSION`，`APP_TITLE = "12306 选票助手（公开版） v<版本>"`；窗口标题、托盘 title（`name="ticket12306_public"` 不变）、托盘 notify 使用 `APP_TITLE`；`single_instance.WINDOW_TITLE` 基础标题与独立互斥体 `Local\12306TicketAssistant.Public.Desktop.SingleInstance` 保持 v1.4.1 设定；`activate_existing_window()` 改 `EnumWindows` 前缀匹配 `title` 或 `title + " v..."`。
- 工作区 `tools/dev.py`（Phase 0）：`status`/`quick`/`full`/`docs`，`full` 并行跑个人版+公开版全量，日志写 `work/logs/`，屏幕仅摘要并校验生产日志字节数不变；`AGENTS.md` 增三档验证约定。
- 测试：`tests/test_duplicate_guard_ui.py` 增 `test_window_title_includes_version`；`dev.py quick` 通过（个人 11 项/公开 12 项）；`dev.py full`：个人 359 项通过（71.4s）、公开 **285 项通过**（72.5s），并行总耗时 74.4s，生产日志大小未变；证据 `work/phase0_full_20261225.log` 与 `work/logs/full_*.log`；提交与推送记录见交付文档。
- Phase 1（同日，工具类）：工作区 `dev.py map` 生成 `deliverables/PROJECT_MAP.md`；`dev.py port --check` 核对公开版 9 个共享模块与个人版一致（battle_report/scenario_dialog/single_instance 由适配规则生成）；`single_instance.py` 仅统一激活窗口注释（无功能变化，v1.4.3 版本号不变）。
- v1.4.4：`login_qr.py` 纳入共享清单（第 10 个，原样 port，无需适配）——公开版 `verify_cookie` 获得 uamtk 刷新登录票据后再复查 + `return_cookie=True` 返回刷新后 Cookie（默认仍二元组；公开版无后台登录保活）。新增 `tests/test_login_qr_shared.py` 3 项；`dev.py quick --repo public login_qr.py tests.test_login_qr_shared tests.test_account_isolation tests.test_readiness tests.test_sale_mode tests.test_account_tasks` 52 项通过（1.5s）；`dev.py full --repo public` **288 项通过**（OK，43.0s，生产日志 49799 字节未变；`work/logs/full_public_20261225-203927.log`）；`dev.py port --check` 10 个共享模块一致。
- v1.5.0（Phase 2 单源化）：公开仓库由个人版母版 `tools/dev.py publish-public` 导出，不再手工维护第二份；代码统一为模块化 UI/引擎/精确校时/只读观测/极速开售/遥测关闭/无后台保活（profile_config.py 由导出脚本写入 `PROFILE="public", IS_PUBLIC=True`）。导出树测试 **345 项通过**；公开版过期文件 `notify_dialog.py` 自动移除。
- v1.6.0（六项改进）：公开版新增默认关闭的「开售前保活/预检」复选框、`error_guidance` 中文下一步建议、`run_history` 最近 8 轮战报与脱敏诊断摘要复制、托盘「检查新版本」「退出并重启更新」、publish-public 7 项自动化测试与发版文档版本强校验、Windows GitHub Actions（compileall + ruff 关键规则 + 全量测试）。profile_config 仍由母版导出生成；公开文档由公开仓库维护。
- v1.6.1：检查新版本改 raw `main/VERSION` 优先（实测约 0.64s，避免旧 Release v1.3.3 与 API 回退慢），超时 2.5s；主窗口顶栏与「更多」菜单新增「检查新版本」直达按钮（检查中显示禁用状态），不再只藏在托盘。
- v1.6.2：统一检查新版本来源为公开仓库主分支 `main/VERSION`（raw → jsDelivr CDN → GitHub API contents?ref=main base64），彻底移除 releases/latest 与 tags 读取，修复在 1.3 与 1.6 之间跳动的问题；失败时明确提示无法获取 main/VERSION。
- v1.6.3：修复最小化后点关闭退不出、再次启动唤不起的问题——`_on_close` 先还原窗口再弹确认；`CloseConfirmDialog` 对不可见/最小化父窗口取消 transient、屏幕居中、短暂 topmost/wait_visibility；`single_instance` 新增命名事件 signal/consume，`activate_existing_window` 区分最小化/隐藏窗口并通知已有进程在 Tk 线程 deiconify；新增回归测试。
- v1.6.4：修复 v1.6.3 中 `wait_visibility()` 对已可见关闭确认框永久阻塞导致直接点 X 卡死；移除该调用，新增真实 Tk 关闭确认框可见/返回回归测试。
- v1.6.5：修复最小化还原后关闭确认框仍不可见的真因——Windows Tk 对刚从最小化还原的父窗口设置 `transient` 会使子窗口保持 withdrawn，同时 grab_set 生效导致假死；关闭确认框彻底移除 `transient(app)`，新增 iconify→deiconify→ask_close_action 真实 Tk 回归测试。
- v1.6.6：修复 Windows GitHub Actions 测试失败——`test_ui_layout.py` 不再硬编码 760px 高度，按 `max(520, screen_h-80)` 断言自适应高度；内容超高时要求纵向滚动条并验证可滚动到底部按钮；新增 768 高屏幕模拟回归测试。
- v1.6.7：修复 v1.6.6 测试在远程 768 高屏分支的 `AttributeError`（ScrollFrame 无 canvasy → 改用 `sale_scroll.canvas.canvasy(0)`）；workflow 增失败注解和 Step Summary 便于后续远程诊断。
- v1.6.8：公开版隐藏只读观测入口（`SaleModeDialog` 不再显示观测复选框/提示/计划，场景方案库隐藏并拒绝 observe，旧 observe 预约方案跳过而非转真实下单，CLI 不注册 `--observe`）；个人版保留。README 与 v1.6.8 Release 已用公开版 v1.6.8 重新截取并上传截图（开售弹窗不含只读观测）。
- v1.6.9：同步母版 v1.38.9 两项改动——多候选车次轮换（确认占座被容量原因拒绝后该车次冷却 2.5 秒，下一轮优先尝试其他已勾选候选车次，无可用候选时回退原车次；开售边界探测命中被拒同样记录冷却）与「本轮战报」弹窗自适应（正文纵向滚动，按内容适配屏幕可用高度，操作与底部按钮固定可见）。
