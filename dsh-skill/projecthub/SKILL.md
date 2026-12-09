---
name: projecthub
description: 在本机 ProjectHub 看板上按会话目录找到对应项目，查看任务、预览范围与验收标准，对已明确交办的任务核对范围后直接认领，并在完成后写报告、回交到「待审查」。当用户提到任务编号（如 AL-0001）、问 Hub 上有什么任务、让你处理/领取某个任务、或要汇报完成情况时使用；只做会话内的按需操作，不后台轮询、不自动接单。 支持验收结论与明确授权后的同卡退回返工。
whenToUse: 用户提到 ProjectHub、Hub 任务、任务编号，或要求查看/领取/回交任务时。
---

# ProjectHub 会话内协作

ProjectHub 是只监听回环地址的本机看板。本 Skill 说明**怎么用**：发现 Hub → 用工作目录匹配项目 → 预览 → 条件认领 → 协作 → 回交。具体审查档位、安全策略与项目规则由 Hub 当前生效的设置和用户要求决定，不在本文硬编码。

**用户明确交办执行某个任务后，核对项目、任务、执行者和范围，符合即直接认领并开工，不另弹确认。仅让你查看、分析或预览时，不认领。超出交办范围或 Hub 明确要求额外审批时再确认。**

## 1. 发现与定位

```bash
python scripts/projecthub_client.py discover
python scripts/projecthub_client.py projects
```

- 发现顺序：`--endpoint`/`PROJECTHUB_ENDPOINT` → 用户级端点记录 → `127.0.0.1:8765`。只连回环、禁代理与重定向、不扫端口。
- `version_too_old`：提示升级 Hub；`unreachable`：先确认服务是否启动，不要反复换端口猜。
- `multi_instance`：把实例列给用户，请其指定或停掉多余实例，不自动挑。

查看、认领或回交已登记项目的任务时，项目匹配用当前会话目录与 `git rev-parse --show-toplevel`。以下情况停下并请用户指定，**不写状态、不改代码**：`no_match`、`ambiguous_project`、`repo_outside`、`cross_project`。

### 无项目任务

- 用户明确给出任务号或已明确交办该卡时，先用 `show <任务号>` 核对卡片。仅 Hub 返回的 `project_id` 确实为空字符串时，才按无项目任务处理；不能把有项目但目录未匹配、未知项目或跨项目任务按无项目处理。
- 预览、认领（以及确需授权时的 approve）和回交都用同一任务号，不加 `--project`。`--cwd` 仍指向实际工作目录。用户只要求查看时不要认领；无项目不是越权理由。
- 非 DSH 执行者在 claim 和 report 显式传 `--agent <执行者 ID>`，与用户交办和卡片指派一致，例如 `--agent MiniMax`。不猜执行者、不代其他 Agent 认领。客户端或服务端过旧时升级后重试，不换项目、不跳过校验。
- 产物留在实际工作目录。报告默认写入 Hub 报告目录；需要附件时，把获准提交的必要证据副本放进同一卡的报告目录，不扩大 Hub 文件白名单。回交后复读同一任务，核对状态为「待审查」且归属仍为空。

### 建立任务单

- 用户明确要求建卡时，先按用户指定或明确可判断的归属匹配项目。若确实不属任何项目（例如本机工具、个人杂项），或当前目录匹配返回 `no_match`，不要仅凭没有项目或 Git 根目录就拒绝建卡；先确认任务没有明确归属，再读取同一 Hub 的 `GET /api/settings`。
- `settings.task_policy.allow_unregistered_projects = true` 时，可用 `POST /api/tasks` 建立无项目任务：省略 `project_id`（或留空），也不传 `project`、不虚构项目、不为建卡自动注册项目。若开关关闭且找不到明确归属，说明需要指定项目或开启开关；除非用户明确要求，不代改设置。若多个项目都有可能或任务明确属于另一项目，先核清归属，不用无项目任务掩盖冲突。
- 建卡只登记任务。用户本次未明确指定执行者时，不传 `assigned_agent`（界面保留「未指派」），正文也不写默认执行者或模型，不替用户选，不为此追问。明确指定时才填写对应执行者；仅建卡不认领、不启动 Agent，也不标「进行中」。
- 按本机接口契约提交（`X-ProjectHub: 1`）；成功后读回编号、项目归属和执行者。先核对实际错误再报告，不把会话的项目匹配错误当成 Hub 禁止建卡。

## 2. 查看与预览（只读）

```bash
python scripts/projecthub_client.py list --status 待执行
python scripts/projecthub_client.py show AL-0001
python scripts/projecthub_client.py preview AL-0001 --cwd <会话工作目录>
```

`preview` 展示编号、项目、匹配目录、目标、范围、验收、revision 与报告落点，**不写任何状态**；任务处于「需返工」时还会显示本轮返工内容，返工轮次必须使用新的领取 operation id。返工要求可由用户在网页任务详情里手动编辑（「当前返工要求 → 编辑」），编辑会带上当前 revision；AI 只有在用户明确要求时才修改返工要求，修改后要重新读取再领取。用户只要求查看时，返回预览；已交办时，核对无冲突即可继续，不把预览变成确认弹窗。

## 3. 认领

已明确交办且预览核对无误时，直接执行：

```bash
python scripts/projecthub_client.py claim AL-0001 --cwd <会话工作目录> \
  --operation-id al-0001-claim-<唯一后缀> --yes
```

- `--yes` 只是提交认领的开关，不是独立审批；普通认领不先调用 `approve`，也不传 `--approval`。仅在 Hub 生效策略明确要求授权记录时，按该策略办理，不跳过检查。
- `--operation-id` 必填且唯一；同一次领取重试原样复用，不要与另一个客户端共用。
- 客户端先复读 revision 再条件领取。`version_conflict`/`already_claimed`/`not_assignable`/`invalid_state`/`scope_required`/`scope_conflict` 时停下说明，不循环重试、不接管别人的任务。
- 若任务要求修改范围，先声明并检查冲突：

```bash
python scripts/projecthub_client.py scopes AL-0001 --path src/ --kind dir --check
python scripts/projecthub_client.py scopes AL-0001 --path src/ --kind dir --register --yes
```

范围重叠、父子目录或 worktree 合并风险会返回冲突。登记后领取会拍快照；回交时按快照核对越界路径。

## 4. 协作

```bash
python scripts/projecthub_client.py discuss AL-0001
python scripts/projecthub_client.py discuss AL-0001 --post "说明" --kind question --yes
```

- `question`/`blocker`/`handoff` 只是协作信息，不授予执行权、不自动唤醒任何 Agent。
- 用户可编辑自己写的留言；Agent 原文不能被覆盖。编辑冲突时保留输入并重新读取。

## 5. 回交

1. 默认由客户端生成报告，落到 `data/reports/<任务号>/<清洗后的 operation_id>-<sha1 前10位>.md`；也可用 `--report-file` 指定已有文件。预览阶段不建目录、不写文件。
2. 证据放在 Hub 可读且用户同意写入的位置；不支持的类型要说明。
3. 用稳定 operation id 回交：

```bash
python scripts/projecthub_client.py report AL-0001 --cwd <会话工作目录> --yes \
  --operation-id al-0001-<日期>-1 --approval apr-xxxxxxxxxxxx \
  --summary "完成了什么" \
  --changed-file src/a.py \
  --check "python -m unittest … -> OK" \
  --evidence data/reports/AL-0001/al-0001-<日期>-1.md \
  --risk "未验证项"
```

- 不加 `--yes` 不会回交；同 ID 重跑幂等，不要换 ID 重报。
- 标准审查是否要求实际执行结果、要求几条检查，以 Hub 当前档位为准。只有计划、空箭头、`未执行`/`跳过`/`未验证` 的记录不能当作通过；如实记录通过、失败或跳过原因。
- 越界回交默认 `409 scope_violation`；只有用户确认后才能用 `allow_out_of_scope=true` 并写明原因，报告/备注会留审计。
- 超时或网络错误先 `show` 复读确认是否已受理，禁止盲重试。
- 不改写旧报告或他人备注；冲突时保留对方内容并说明 revision。
- 回交只到「待审查」。**只有用户验收后才能标「已完成」**；受阻用「阻塞」。

### 验收与退回返工

- 只要求验收、审查或给建议时，不改变卡片。若未通过，在结论中写清可直接交接的返工内容：实际表现与预期、证据、要改的范围和最小复验；区分已确认缺陷与尚未验证。
- 用户明确要求退回返工时，在同一已匹配项目的「待审查」卡上使用「退回返工」，将上述内容写入专用「返工内容」栏。不新建任务，不覆盖任务正文、旧报告或执行者，也不以评论或只改状态代替。按当前 Hub 审批规则操作。
- 首选详情页操作。按已安装版本的 HTTP 契约操作时，先 GET `/api/tasks/<任务号>` 核对项目、状态与 revision，再向同一回环实例 POST `/api/tasks/<任务号>/rework`（`X-ProjectHub: 1`，JSON 字段 `note`、`expected_revision`）。此接口一次写入返工内容并切到「需返工」；版本不支持时不得用普通状态更新模拟。
- 提交后复读同一任务，核对状态为「需返工」、`rework_note` 与提交内容一致、修订已推进。冲突、超时或断线先复读，不盲重试或覆盖新修订。仍没写入时，交付可复制的返工正文并明确未写回。
- 执行者收到明确交办后，先预览原任务和当前返工内容，再按认领流程重领；回交仍用同一卡和新报告，不清空旧报告。

## 6. 常见问题

- **已登记项目任务目录匹配失败**：显式 `--cwd`；仍失败就停下来问用户项目登记。
- **接口 409**：读错误码与详情，先刷新任务再决定；不要用新 operation id 绕过冲突。
- **版本太旧**：让用户升级 Hub，不要继续写。
- **脚本读不到**：Skill 通常在 `~/.dsh/skills/projecthub/scripts/`；沙箱受限时说明限制，按 README 的 HTTP 契约调用，不扫端口、不连非回环地址。

## 7. 边界

- 只在用户明确要求时操作，不后台轮询、不自动接单、不跨会话常驻。
- `X-ProjectHub: 1` 只是写入格式约定，不是身份验证。
- 不访问 Hub 文件白名单之外的路径；不修改任务的 model/执行配置。
- 不通过文档或客户端绕过正在生效的授权、项目隔离与安全设置。
