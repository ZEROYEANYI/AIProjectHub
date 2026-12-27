# ProjectHub 按需附录

> 只在遇到复杂接口、建卡、授权/范围细节、返工编辑或排障时阅读；日常执行只需主 [SKILL.md](SKILL.md)。

## 1. 旧接口仍可用（手动/兼容）

~~~bash
ph discover
ph projects
ph list [--status 待执行]
ph show AL-0001
ph preview AL-0001 --cwd <实际项目目录>
ph claim AL-0001 --cwd <实际项目目录> --yes --operation-id <唯一标识>
ph report AL-0001 --cwd <实际项目目录> --yes --operation-id <唯一标识> --summary "..." [--check "..."] [--evidence ...]
~~~

- 旧 claim/report 仍需显式 --yes 与唯一 operation-id；同一次重试原样复用。旧 report 保留原接口与报告格式，仍只到待审查/阻塞。
- scopes、discuss、verify、approve、delete、restore、archive、rework 等手动接口继续保留。看板命令行参数以 ph -h / ph <命令> -h 为准。
- start/finish 是新主路径，不替代或删除旧命令；不要混用旧命令和 start 的自动领取标识来“接管”。

## 2. 建卡与交付模式（仅用户要求建卡时）

- 先按用户指定或明确归属匹配项目。只有 Hub 的 GET /api/settings 返回 task_policy.allow_unregistered_projects=true，且任务确无项目归属时，才可用 POST /api/tasks 建无项目任务：省略 project_id 或留空，不传 project、不虚构项目、不自动登记项目。不代改设置。
- 用 POST /api/tasks 提交 JSON 并带 X-ProjectHub: 1。未明确指定执行者时省略 assigned_agent（保留未指派）；不替用户选模型。建卡只登记，不认领、不启动 Agent、不标进行中。
- 创建时可选交付模式：传 review_tier 为 lightweight（轻量）或 standard（正式）；也接受 delivery_mode 别名 formal / 正式 / 轻量。省略则沿用旧行为：继承项目默认。PATCH /api/tasks/{id} 也支持切换，仍按 expected_revision 条件更新。
- 轻量：适合小修、文案、美术微调。报告是“交付摘要”，只需摘要与必要验证；可不填 --check。
- 正式：适合复杂开发、关键逻辑、发布验收。报告是“交付报告”，包含摘要、改动文件、检查结果、未验证项、证据、剩余风险。必须至少一条 --check 且是实际执行结果；授权范围还必须预先列出检查命令。
- 两种模式都复用同一套评审与安全校验；只影响交付记录要求，不提供绕过范围、项目隔离、授权、并发或证据白名单的开关。旧任务 review_tier 为空时继续继承项目配置（默认 lightweight），不被重写。

## 3. start / finish 契约与幂等

~~~bash
ph start AL-0001 --cwd <实际项目目录> [--agent Codex|MiniMax|...] [--approval apr-... --workspace <目录>]
ph finish AL-0001 --cwd <实际项目目录> --summary "..." [--changed-file 路径]... [--check "命令 -> 实际结果"]... [--unverified 说明]... [--evidence 路径]... [--risk 说明] [--agent <执行者>]
~~~

- 全局选项 --endpoint / --port / --json 放在子命令前可覆盖；一般不需要 --endpoint。
- start 自动发现本机回环 Hub、校验兼容性、匹配实际目录/Git 顶层、核对项目/执行者/状态/revision/范围/授权，再条件认领并读回。支持无项目任务与未指派任务；不强制新执行者。非 DSH 必须是卡片指派或可领的启用执行者，显式 --agent。
- start 只对明确交办执行调用；浏览/审查/分析只读。start 成功后返回正文、验收、交付模式、工作目录与报告目录；不再逐个手动跑前置命令。
- finish 只回交当前由你领取且处于进行中的任务到待审查。--summary 必填；--changed-file/--check/--unverified/--evidence 可重复。证据相对路径按 --cwd 解析；文件须存在且在 Hub 允许读取的根内，不扩白名单、不放凭据。需要附件副本时请放在本任务报告目录等获准位置。
- --check 只收实际执行结果，例如 "python -m unittest -> 12 tests OK"、"pytest -q -> 1 failed"、"npm test => exit 0"；裸命令、空箭头、计划、跳过、未执行、未验证一律拒绝。未运行项写 --unverified，不能写成通过。轻量提交未运行项同样只进未验证栏，不伪造检查。
- --evidence 是可选附件；正式报告总保留证据章节（未附则注明）。finish 不接受把状态改为已完成；成功输出仅任务号、待审查与报告位置。实际阻塞等旧流程仍可用 report --status 阻塞，但需显式旧式参数，不要伪称 finish 成功。
- 幂等记录在用户级端点目录旁 client-state（Windows 默认 %LOCALAPPDATA%\ProjectHub\client-state）。键含 Hub instance_id、任务、实际目录与执行者；分别保存本次 claim/finish 的 operation ID、revision、授权参数和内容指纹，有进程锁串行化同一键。不要手改或删除记录来绕过冲突。
- 同参数重跑成功的 start/finish 幂等读回，不额外写库；finish 已受理后不同摘要/改动/检查/证据会被拒绝，不覆盖旧报告。返工重新 start 才换新 claim ID 并开启新一轮 finish。operation ID 不是身份认证，只防重复写入。

## 4. 超时、冲突与最短处理

退出码：0 成功；1 参数/校验错误；2 旧接口缺 --yes 的预览；3 冲突/不可写；4 网络不可达或结果未确认；5 版本/接口不兼容。失败信息在 stderr（旧授权预览在 stdout）。

| 错误码 | 含义 | 最短处理 |
| --- | --- | --- |
| unreachable / bad_response | Hub 不可达、响应异常 | 确认本机 Hub 已启动或请用户看端点；不扫端口、不盲重试 |
| timeout_unconfirmed | 提交后超时且读回仍不能确认 | 确认服务恢复后原样重跑同一条 start/finish（同任务同参数），自动读回并复用 ID；不要换新 ID 或改摘要 |
| version_too_old / incompatible | Hub 过旧或字段不兼容 | 请用户升级 Hub，不跳过校验 |
| multi_instance | 多个可连实例 | 把列表交用户，用 --endpoint 指定或停掉多余实例，不自动挑 |
| no_match / ambiguous_project / repo_outside | 目录不匹配、嵌套歧义、仓库越界 | 停手请用户确认项目/目录或登记，不写状态不改代码 |
| cross_project | 任务属于别的项目 | 停手核对任务归属和工作目录，不切项目强做 |
| not_assignable | 执行者不符或为占位执行者 | 由被指派者以 --agent 对应 ID 操作；未指派可由任一启用真实执行者领取；不代领、不改派 |
| already_claimed | 已被其他领取持有 | 交给持有者继续；不接管、不新开 ID 重试 |
| version_conflict | revision 被外部改 | 先 show 看最新；仍由你执行再 start；finish 版本冲突则确认最新状态/返工，不覆盖 |
| invalid_state / already_finished | 状态不可开始/回交或已待审查 | 看最新状态；已完成/已取消由用户处理；待审查等待验收；不同内容不重复回交 |
| operation_in_progress | 另一个本地 start/finish 正在处理同键 | 等它结束再读回，不并发重复操作 |
| scope_required | 任务要求先声明修改范围 | 按错误提示先 scopes <任务号> --path <仓库内路径> --kind dir|file --register --yes，再 start |
| scope_conflict | 范围与其他进行中任务重叠 | 停手并把冲突任务/路径交用户协调，不释放抢占 |
| scope_violation | 回交发现范围外改动 | 默认拒绝；只有用户确认后按 Hub 契约显式放行并留审计，客户端不自动放行 |
| approval_invalid / approval_mismatch / instance_mismatch / workspace_mismatch / approval_stale / approval_unclaimed | 授权记录失效、不匹配、被外部更新或未正确用于领取 | 核对授权与工作目录，失效由用户重新 approve；不绕过 |
| review_requires_checks / review_requires_results | 正式交付缺授权检查命令或实际检查结果 | 按提示补授权检查列表或实际 --check 结果；未运行项写 --unverified，不改档位逃避 |
| report_operation_conflict | 同 operation ID 的内容/报告不同或已受理报告被改 | 用上次原参数读回；已受理内容不覆盖，返工重新开始 |
| invalid_evidence / invalid_report | 附件/报告路径不存在或不在允许目录 | 放回获准的真实证据，不去扩白名单或复制敏感文件 |

- 409/冲突只汇报一次，不循环换 ID/项目/执行者；旧规则中“版本冲突仅重试一次”不授权接管。
- 结果不确定时不要自行改摘要再试；同一次 finish 待确认状态要求参数指纹完全一致，变更会被 report_operation_conflict 拒绝。

## 5. 返工、编辑与历史

1. 用户验收退回后任务为“需返工”，返工内容在 rework_note；只有用户可退回，AI 不把待审查改成需返工。
2. 用户可在网页任务详情“当前返工要求 → 编辑”手动改写；AI 仅在用户明确要求时用 PATCH /api/tasks/{id} 提交 rework_note 与 expected_revision，保存后重新读取。冲突保留用户输入，不覆盖。
3. 返工轮次再次 ph start 同一任务号：客户端识别需返工，自动生成新的 claim operation ID（不能复用旧轮次），返回本轮返工内容。旧手工 claim/report 轮次也必须换新 operation ID，否则 operation_reused。
4. 本轮完成后 ph finish 同卡回交：生成新的 finish operation ID 与新报告，不覆盖旧报告；旧 report_path 文件仍在，原摘要、返工要求会转存进任务备注历史。不清空历史、不新建第二张卡、不自动完成。
5. 不改写旧报告或他人留言；手工 report 的同 ID 摘要、路径、文件哈希必须一致，否则 report_operation_conflict。

## 6. 诊断与沙箱

- 端点发现顺序：显式 --endpoint / PROJECTHUB_ENDPOINT URL → 用户级端点记录（Windows %LOCALAPPDATA%\ProjectHub\run-endpoint.json，同目录 endpoints/ 每实例一份）→ --port / PROJECTHUB_PORT → 127.0.0.1:8765。只连回环，禁代理/重定向，不扫端口。PROJECTHUB_ENDPOINT 若是非 URL 则作为记录路径覆盖。
- 端点记录过期或 pid/instance_id 不一致：重启对应 Hub 会重写；多实例交用户决定，不自动删记录或挑一个。
- 脚本在沙箱读不到：用本 Skill 目录下脚本的绝对路径（Windows 可用 py -3），--cwd 仍指实际项目；不要 cd 到 Skill 目录后把相对 --cwd 指错。只有确实无法运行时才说明沙箱限制，并可按 SKILL/README 的本机 HTTP 契约由用户决定处理，不连非回环地址、不绕过授权。
- 完整 HTTP 接口、字段与部署说明在仓库 README；本附录只列 Agent 日常会用到的判断。

## 7. 不变的安全边界

- 本地优先、用户手动触发、会话内按需操作；不引入 MCP、自动接单、后台轮询或额外服务。
- X-ProjectHub: 1 是写入格式约定，不是身份认证；不借文档或客户端绕过项目隔离、范围、授权、并发与证据白名单。
- 不访问白名单外文件，不修改任务 model/执行配置，不推送/发布除非用户明确要求。只回交待审查，完成只由用户确认。
