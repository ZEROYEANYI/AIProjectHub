# projecthub skill

把 `projecthub` 安装到 DSH 的用户级 skill 目录，让会话按需查看本机 ProjectHub 任务，并在用户明确交办后直接认领、执行和回交；认领不另问一次。仅查看时不认领。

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

重复执行 `install.ps1` 即可覆盖 `SKILL.md`、`README.md` 与 `scripts\*.py`；不会动 skill 目录里的其他文件。

## 卸载

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall.ps1        # 只预览
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall.ps1 -Yes   # 执行
```

只会删除 `...\skills\projecthub` 这一个目录，并在删除前校验路径。

## 用法

```powershell
python scripts\projecthub_client.py discover
python scripts\projecthub_client.py projects
python scripts\projecthub_client.py list --status 待执行
python scripts\projecthub_client.py show AL-0001
python scripts\projecthub_client.py preview AL-0001 --cwd E:\work\repo
python scripts\projecthub_client.py claim AL-0001 --cwd E:\work\repo --yes `
  --operation-id al-0001-20261130-1932-a1b2
python scripts\projecthub_client.py report AL-0001 --cwd E:\work\repo --yes `
  --operation-id al-0001-20261130-1 --summary "..." --check "..." --evidence ...
```

`claim` 必须显式传唯一的 `--operation-id`（建议“任务号-时间-随机后缀”），同一次领取重试时原样复用；省略会直接报错，不再自动生成。`claim` 与 `report` 没有 `--yes` 时只打印预览/待办并退出，不写 Hub。`--yes` 是提交开关；已交办且核对无冲突时直接用，不需要单独申请审批记录。`report` 的预览不会创建目录或报告文件。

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
- **报告被拒**：确认 `report_path`/证据都在 Hub 允许读取的根内、文件存在且不是 `.env`/密钥/`.git` 等敏感路径。同一 operation id 的摘要、报告路径或文件内容与已受理记录不一致时返回 `report_operation_conflict`；换新任务/新操作，不要改旧报告。

## 测试

```powershell
python -m unittest discover -s tests -p "test_*.py"
```

测试用本地假 Hub，不依赖真实服务，也不会写真实数据库。
