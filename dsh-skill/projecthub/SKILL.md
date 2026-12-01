---
name: projecthub
description: 在本机 ProjectHub 看板上按会话目录找到对应项目，查看任务、预览范围与验收标准，经用户明确授权后条件领取，并在完成后写报告、回交到「待审查」。当用户提到任务编号（如 AL-0001）、问 Hub 上有什么任务、让你处理/领取某个任务、或要汇报完成情况时使用；只做会话内的按需操作，不后台轮询、不自动接单。
whenToUse: 用户提到 ProjectHub、Hub 任务、任务编号，或要求查看/领取/回交任务时。
---

# ProjectHub 会话内协作

ProjectHub 是只监听回环地址的本机看板。本 Skill 说明**怎么用**：发现 Hub → 用工作目录匹配项目 → 预览 → 授权后领取 → 协作 → 回交。具体审查档位、安全策略与项目规则由 Hub 当前生效的设置和用户要求决定，不在本文硬编码。

**已有任务授权覆盖的领取、执行和回交，不必重复征求同一份同意。范围变更，或 Hub 当前规则要求新授权时，再展示对应预览并请用户确认。**

## 1. 发现与定位

```bash
python scripts/projecthub_client.py discover
python scripts/projecthub_client.py projects
```

- 发现顺序：`--endpoint`/`PROJECTHUB_ENDPOINT` → 用户级端点记录 → `127.0.0.1:8765`。只连回环、禁代理与重定向、不扫端口。
- `version_too_old`：提示升级 Hub；`unreachable`：先确认服务是否启动，不要反复换端口猜。
- `multi_instance`：把实例列给用户，请其指定或停掉多余实例，不自动挑。

项目匹配用当前会话目录与 `git rev-parse --show-toplevel`。以下情况停下并请用户指定，**不写状态、不改代码**：`no_match`、`ambiguous_project`、`repo_outside`、`cross_project`。

## 2. 查看与预览（只读）

```bash
python scripts/projecthub_client.py list --status 待执行
python scripts/projecthub_client.py show AL-0001
python scripts/projecthub_client.py preview AL-0001 --cwd <会话工作目录>
```

`preview` 展示编号、项目、匹配目录、目标、范围、验收、revision 与报告落点，**不写任何状态**。把预览转述给用户。

## 3. 授权与领取

用户对预览明确同意后，按 Hub 当前策略走授权/领取：

```bash
python scripts/projecthub_client.py approve AL-0001 --cwd <会话工作目录> \
  --workspace <会话工作目录> --git-root <Git 顶层目录> \
  --summary "要做的事与边界" --changed-file src/a.py \
  --check "准备执行的检查" --yes

python scripts/projecthub_client.py claim AL-0001 --cwd <会话工作目录> \
  --operation-id al-0001-claim-<唯一后缀> --approval apr-xxxxxxxxxxxx --yes
```

- 是否需要 `approve`、审查档位、是否要求修改范围、是否允许无项目任务，都以 Hub 当前设置和任务/项目覆盖为准；不要自行假定统一档位，也不要额外自设审批。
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

## 6. 常见问题

- **目录匹配失败**：显式 `--cwd`；仍失败就停下来问用户项目登记。
- **接口 409**：读错误码与详情，先刷新任务再决定；不要用新 operation id 绕过冲突。
- **版本太旧**：让用户升级 Hub，不要继续写。
- **脚本读不到**：Skill 通常在 `~/.dsh/skills/projecthub/scripts/`；沙箱受限时说明限制，按 README 的 HTTP 契约调用，不扫端口、不连非回环地址。

## 7. 边界

- 只在用户明确要求时操作，不后台轮询、不自动接单、不跨会话常驻。
- `X-ProjectHub: 1` 只是写入格式约定，不是身份验证。
- 不访问 Hub 文件白名单之外的路径；不修改任务的 model/执行配置。
- 不通过文档或客户端绕过正在生效的授权、项目隔离与安全设置。
