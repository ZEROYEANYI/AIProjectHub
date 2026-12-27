# projecthub skill

把 `projecthub` 安装到 Agent 的用户级 skill 目录，让会话按需查看本机 ProjectHub 任务，并在用户明确交办后按 **start → 实际工作 → finish** 用两次主要 CLI 调用完成接单到回交；仅查看时不认领，不后台轮询或自动接单。

## 要求

- ProjectHub **1.4.0 及以上**（提供 `revision` 条件写入、`claim`/`report` 接口与运行端点记录）。
- Python 3.9+（客户端只用标准库）。
- Git 可选：只影响「用仓库顶层匹配项目」，非 Git 目录按项目 root 匹配。

## 安装

在 PowerShell 中：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1
```

默认装到 `$env:DSH_HOME\skills\projecthub`；未设置 `DSH_HOME` 时用 `$env:USERPROFILE\.dsh\skills\projecthub`。自定义位置：

```powershell
.\scripts\install.ps1 -Dest D:\tools\dsh\skills\projecthub
```

装完重开 DSH 会话，skill 才会被重新扫描。

## 更新

重复执行 `install.ps1` 即可覆盖 `SKILL.md`、`APPENDIX.md`、`README.md` 与 `scripts\*.py`；不会动 skill 目录里的其他文件。`-Dest` 可用于同步 Codex、DSH、MiniMax 等已有安装副本，无需新增依赖。

## 卸载

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall.ps1        # 只预览
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall.ps1 -Yes   # 执行
```

只会删除 `...\skills\projecthub` 这一个目录，并在删除前校验路径。

## 用法（新版主路径）

以下 `ph` 代表 `python <skill目录>\scripts\projecthub_client.py`。

```powershell
# 只读：查看、审查、分析只执行这些
ph list --status 待执行
ph show AL-0001
ph preview AL-0001 --cwd E:\work\repo

# 用户明确要求执行后：一次接单，自动发现/匹配/核对/条件认领/读回
ph start AL-0001 --cwd E:\work\repo
# 其他执行者（卡片指派或实际执行者）加 --agent，例如 --agent Codex

# 实际工作并自验后：一次自动生成报告、幂等回交并复读为待审查
ph finish AL-0001 --cwd E:\work\repo --summary "修复了空值校验" `
  --changed-file src\a.py --check "python -m unittest -> 12 passed" `
  --unverified "未做跨平台实机"
```

- `start` 自动生成并持久化本次唯一 operation ID；提交超时会先读回，未确认时原样重跑同一条命令会复用 ID，不重复认领。`finish` 同样自动保存回交 ID、revision 与内容指纹；同参数重复调用幂等。不要手改或删除用户级 `client-state` 记录。
- `finish` 的 `--summary` 必填；`--changed-file`、`--check`、`--unverified`、`--evidence` 可重复。`--check` 只填实际执行结果（失败也如实写），未运行/跳过/计划写 `--unverified`，不能标成通过。
- 成功时 `finish` 只输出任务号、待审查状态和报告路径；永远不会自动标已完成，验收由用户确认。
- 任务可选择交付模式：**轻量**只有简短摘要与必要验证；**正式**要求至少一条实际检查结果和详细报告（含改动、证据、未验证项、风险）。旧任务继续继承项目原设置。模式不改变隔离、范围、并发或授权校验。
- 支持无项目任务、未指派任务、显式 `--agent`、旧式 `--approval`/`--workspace` 授权、范围必填和返工重领；详细排障、旧接口与返工编辑见同目录按需阅读的 `APPENDIX.md`。

## 旧接口（保留兼容）

`discover`、`projects`、`list`、`show`、`preview`、`claim`、`scopes`、`discuss`、`verify`、`approve`、`report`、`delete`、`restore`、`archive` 全部保留。旧 `claim` 必须显式传唯一 `--operation-id` 且带 `--yes`；旧 `report` 同样需 `--operation-id`、`--summary`、`--yes`，预览阶段不建目录、不写文件。旧流程的手动操作、报告格式、授权绑定、范围冲突和阻塞回交不变。

## 端点发现

顺序（只连回环，禁代理、禁重定向、不扫端口）：

1. `--endpoint http://127.0.0.1:8765` 或 `PROJECTHUB_ENDPOINT`；
2. 用户级端点记录：Windows `%LOCALAPPDATA%\ProjectHub\run-endpoint.json`，其他 `~/.projecthub/run-endpoint.json`（Hub 成功监听后原子写入，退出时删除；同目录 `endpoints/<instance_id>.json` 每个实例一份）；
3. `--port` / `PROJECTHUB_PORT`；
4. 默认 `http://127.0.0.1:8765`。

`PROJECTHUB_ENDPOINT` 若以 `http://` 开头会当作 URL 覆盖；其他值当作端点记录路径覆盖（便于测试）。

## 退出码

| 码 | 含义 |
| --- | --- |
| 0 | 成功 |
| 1 | 一般错误（参数、报告/证据路径不存在等） |
| 2 | 仅预览，未提交（缺少 `--yes`） |
| 3 | 冲突：版本不符、已被领取、跨项目、项目歧义、多实例等 |
| 4 | 网络：连不上、超时、重定向、非回环 |
| 5 | 版本不兼容（Hub 低于 1.4.0） |

## 排障

- **发现不到 Hub**：先确认服务在跑（`/api/health` 返回 `app=ProjectHub`）。不要换端口猜，也不要扫端口。
- **提示记录过期**：端点记录指向的服务不可用或 pid 不符。重启 Hub 会重写记录；确认没有多开实例后再删对应 `endpoints/*.json`。
- **多实例**：客户端发现两个以上可连实例时报 `multi_instance`；用 `--endpoint http://127.0.0.1:<端口>` 指定要用的那个，不要让它自动猜。
- **领取重试**：必须用 `--operation-id` 固定本次领取；重复执行同一 id 幂等，换新 id 会得到 `already_claimed`。两个客户端不能共用同一个 id。
- **`multi_instance`**：多个 Hub 同时监听。把列表给用户，由其指定 `--endpoint` 或停掉多余实例，客户端不自动挑。
- **`version_too_old`**：升级 Hub 到 1.4.0+，不要用旧版硬写。
- **`no_match` / `ambiguous_project` / `repo_outside`**：说明当前目录与登记项目对不上或有嵌套。请用户确认项目或目录，禁止擅自切项目。
- **`cross_project`**：任务编号属于别的项目。停下请用户确认，不要跨项目领取。
- **回交超时**：先 `show` 复读任务状态与备注，确认是否已受理；禁止换 operation id 盲重试。
- **新版结果未确认**：`timeout_unconfirmed` 表示已提交但读回仍无法确认；服务恢复后原样重跑同一条 `start`/`finish`（同任务、同参数），客户端复用已存 ID 并先读回。
- **报告被拒**：确认 `report_path`/证据都在 Hub 允许读取的根内、文件存在且不是 `.env`/密钥/`.git` 等敏感路径。同一 operation id 的摘要、报告路径或文件内容与已受理记录不一致时返回 `report_operation_conflict`；换新任务/新操作，不要改旧报告。

## 测试

```powershell
python -m unittest discover -s tests -p "test_*.py"
python tests\e2e_delivery.py
```

单元测试用本地假 Hub，覆盖 start/finish、幂等、丢响应读回、两种交付模式、未指派/无项目、范围与返工。`e2e_delivery.py` 在临时目录复制源码并启动隔离真实 Hub，不依赖正式服务，也不会写真实数据库。
