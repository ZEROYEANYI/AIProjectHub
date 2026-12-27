# ProjectHub

本地项目、任务与 AI-HANDOFF 交接的通用管理中枢。

它把多个本地项目的 **任务、Git 只读状态、AI-HANDOFF 交接记录** 集中到一个浏览器面板里。项目不写死在代码里，全部由 `config/projects.json` 登记，因此可以用于任意数量的本地项目。

- 后端：Python 3.10+ 标准库（`http.server` + `sqlite3`），无第三方依赖。
- 前端：原生 HTML / CSS / JavaScript，无构建步骤。
- 数据：`data/projecthub.db`（SQLite，WAL）。
- 网络：默认只监听 `127.0.0.1:8765`，不对外网开放。
- Git：只读（`rev-parse` / `branch` / `status` / `log`），统一带 `--no-optional-locks` 且 `GIT_OPTIONAL_LOCKS=0`，读取状态不会改写 `.git/index`。
- AI-HANDOFF：只读接入现有目录，不移动、不改写历史文件；新请求沿用项目自己的模板与命名规则。

## 1. 快速开始

首次使用先从示例复制本机配置，再编辑项目路径：

```powershell
cd <ProjectHub 目录>
Copy-Item config\projects.example.json config\projects.json
notepad config\projects.json
```

然后启动：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start.ps1
```

脚本会检查 Python、初始化数据库、启动服务并打印地址：

```text
http://127.0.0.1:8765
```

浏览器打开该地址即可。停止服务：在启动窗口按 `Ctrl+C`，或运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stop.ps1
```

可选参数：

```powershell
# 换端口
powershell -File scripts\start.ps1 -Port 8790

# 换监听地址（非回环地址必须先改配置里的 allow_remote）
powershell -File scripts\start.ps1 -BindHost 127.0.0.1

# 不自动打开浏览器
powershell -File scripts\start.ps1 -NoBrowser
```

环境要求：

| 依赖 | 要求 | 说明 |
| --- | --- | --- |
| Python | 3.10+ | 已验证 3.14.9；也可用 `PROJECTHUB_PYTHON` 指定 `python.exe` |
| Git | 可选 | 没有 Git 时面板仍可用，只把仓库显示为不可用 |
| 浏览器 | 任意现代浏览器 | 不需要 Node.js |

也可以直接运行：

```powershell
python src\server.py --port 8765
```

### 桌面快捷方式

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\create-shortcut.ps1
```

默认在桌面创建 `ProjectHub.lnk`。双击后：

1. 检查配置端口上的 `/api/health` 是否属于**当前解压目录**（比对 `root_dir`，旧版回退比对 `config` 路径）；
2. 属于当前目录就直接打开；不属于则在后台启动当前目录的服务（无控制台窗口），最多等待约 30 秒；
3. 如果配置端口被另一套 ProjectHub 占用，自动改用后面的空闲端口，并把实际端口写入 `logs/instance.json`，绝不打开另一套实例；
4. 服务就绪后打开当前实例的浏览器地址。

可选参数：

```powershell
# 自定义名称或位置
powershell -File scripts\create-shortcut.ps1 -Name "我的项目中枢" -DesktopPath "D:\Shortcuts"

# 在项目根目录也放一份（双击同样是启动/打开本目录实例）
powershell -File scripts\create-shortcut.ps1 -DesktopPath "<ProjectHub 目录>"
```

快捷方式启动的服务在后台运行，用 `scripts\stop.ps1` 停止。`stop.ps1` 会先读本目录的 `logs\instance.json`，校验监听进程确实指向本目录的 `src\server.py`；即使本机另一套 ProjectHub 占着 8765，也不会误停它。停止后会清理本实例写在 `run-endpoint.json` / `endpoints\<instance_id>.json` 的发现记录，其他实例的记录保留。

## 2. 目录结构

```text
ProjectHub\
├── README.md
├── config\
│   ├── projects.json          # 本机项目登记（唯一路径来源，不提交到公共仓库）
│   └── projects.example.json  # 通用配置样例
├── data\
│   └── projecthub.db          # SQLite，自动创建；已 gitignore
├── src\
│   ├── server.py              # HTTP 服务、JSON API、静态文件、文件白名单
│   ├── database.py            # SQLite 连接、建表与迁移
│   ├── project_manager.py     # 配置校验、项目状态、文件白名单根
│   ├── task_manager.py        # 任务 CRUD、ID 分配、状态统计
│   ├── git_reader.py          # 只读 Git
│   └── adapters\
│       └── ai_handoff.py      # AI-HANDOFF 扫描/去重/导入/生成请求
├── web\
│   ├── index.html             # 单页：总览 / 任务 / 交接记录
│   ├── style.css              # 深色中性主题
│   └── app.js                 # 原生 JS，全部数据走 API
├── scripts\
│   ├── start.ps1              # 检查环境 → 初始化 → 前台启动
│   ├── stop.ps1               # 停止配置端口上的 ProjectHub 服务
│   ├── launch.ps1             # 供快捷方式调用：按需后台启动并开浏览器
│   ├── tray.ps1               # 托盘：启动时自动后台启动本地服务，菜单可切换开机自启
│   ├── autostart.ps1          # 当前用户开机自启（启动文件夹快捷方式）的查看/启用/禁用
│   ├── create-shortcut.ps1    # 创建桌面快捷方式
│   ├── build-dist.ps1         # 按明确清单制作 Windows 分发包
│   ├── backup.ps1             # 在线备份数据库 + 配置
│   └── backup_db.py           # SQLite backup API 辅助脚本
├── tests\
│   └── test_projecthub.py     # 标准库 unittest
├── logs\
│   ├── server.log             # 轮转日志（2 MB × 3）
│   └── instance.json          # 快捷方式启动的实际端口/PID（按目录区分）
├── backups\                   # 备份输出，默认 gitignore
├── dist\                      # 分发包输出，默认 gitignore
└── docs\                      # 勘察、实现与测试记录（不进入分发包）
```

数据库、日志、备份和本机配置都不会被提交（见 `.gitignore`）。项目源码与文档不会被复制进 ProjectHub。

## 3. 项目配置

首次使用：

```powershell
Copy-Item config\projects.example.json config\projects.json
```

然后按实际路径编辑 `config/projects.json`。所有项目路径只出现在这个文件里，程序不硬编码项目名称或目录。

每个项目：

| 字段 | 含义 |
| --- | --- |
| `id` | 稳定标识，只能含字母、数字、`_`、`-`；用于 API 和数据库，不随显示名变化 |
| `name` | 面板显示名称 |
| `code_prefix` | 任务 ID 前缀，必须为字母且在配置内唯一，例如 `WEB` |
| `description` | 面板上的一句话说明 |
| `root` | 项目根目录（真实路径） |
| `repos` | Git 仓库数组；每项含 `id`、`name`、`path`，支持一个项目多个仓库 |
| `handoff_dir` | 结构化 AI-HANDOFF 根目录；没有就写 `null` |
| `handoff_template_dir` | 交接模板目录；没有就写 `null` |
| `handoff_files` | 单文件交接简报的绝对路径数组 |
| `docs` | 需要允许从面板打开文档的目录数组 |

示例：

```json
{
  "id": "my-project",
  "name": "我的项目",
  "code_prefix": "MP",
  "description": "一句话说明",
  "root": "D:/Work/my-project",
  "repos": [
    { "id": "main", "name": "主仓库", "path": "D:/Work/my-project" }
  ],
  "handoff_dir": "D:/Work/my-project/AI-HANDOFF",
  "handoff_template_dir": "D:/Work/my-project/AI-HANDOFF/templates",
  "handoff_files": [],
  "docs": ["D:/Work/my-project/docs"]
}
```

路径改完后需要**重启服务**（配置在启动时读取，刷新页面不会重新加载）。路径不存在时，对应卡片会显示“待配置”和具体原因，其他项目不受影响。

服务配置也在同一文件：

```json
"server": { "host": "127.0.0.1", "port": 8765, "allow_remote": false }
```

默认拒绝绑定非回环地址；确实需要局域网访问时，把 `allow_remote` 显式改为 `true`，并自行承担风险。

### 交接能力分档

项目卡片按实际可用的交接资源显示三种状态：

| 状态 | 判定 | 能力 |
| --- | --- | --- |
| 结构化交接 | `handoff_dir` 存在 | 扫描 `requests/`、`archive/`；目录和模板齐全时可生成新请求 |
| 已接入单文件简报 | 没有结构化目录，但 `handoff_files` 中至少一个文件存在 | 作为单文件记录导入，状态通常为“待核实” |
| 未接入 AI-HANDOFF | 以上都没有 | 只做任务登记 |

“生成 AI-HANDOFF 请求”按钮只对具备完整结构化交接目录和模板的项目开放。

## 4. 任务与状态

任务存在 SQLite 中，重启服务不丢失。ID 由项目前缀 + 4 位序号自动分配，例如 `MP-0001`；在事务内取号，唯一索引兜底，不会复用已删除任务的编号。

统一状态：

| 状态 | 含义 |
| --- | --- |
| 待规划 | 需求尚未形成可执行任务 |
| 待执行 | 任务已经明确 |
| 进行中 | Agent 正在实现 |
| 待审查 | 实现已提交，需要审查 |
| 需返工 | 审查退回，返工内容在任务详情顶部；回交后转历史 |
| 待体验 | 需要人工实际体验 |
| 阻塞 | 遇到问题无法继续 |
| 已完成 | 验收完成 |
| 已取消 | 不再继续 |
| 待核实 | 仅用于从交接文件导入、但源文件没有明确状态的任务 |

优先级：`高` / `中` / `低`。执行者：`DSH` / `Codex` / `人工` / `未指派`。

从 AI-HANDOFF 导入的任务带 `status_source=auto`，会随源文件状态刷新；一旦在面板里手动改过状态，就变成 `manual`，后续同步不会覆盖。这个设计避免“人工确认过的状态被旧文件改回去”。

任务删除采用**逻辑删除**：详情页点“删除任务”并二次确认后，任务从列表、详情、统计和最近活动中移除，但 `task_id`、序号和交接文件关联保留。已删除的导入任务不会被后续同步重新创建；继续新建任务也不会复用旧编号。数据库里仍可通过 `deleted_at` 查到记录，便于审计。

### 4.1 无项目任务策略

任务页筛选栏下方有“允许无项目任务”开关，值保存在 `config/projects.json` 的 `task_policy.allow_unregistered_projects`，默认 `false`。

- **关闭（默认）**：`POST /api/tasks` 的 `project_id` 必须是已登记项目。若未登记，请求必须带 `project` 元数据（至少 `id`、`name`、`code_prefix`、`root`，`root` 必须真实存在），服务端会**自动登记项目并创建任务**；缺少元数据返回 400 `project_required`，不会留下 `project_id` 指向不存在项目的孤儿任务。
- **开启**：允许 `project_id` 未登记甚至为空。任务仍会按请求里的 `code_prefix`（或项目 ID 前三个字母）分配编号，但不会自动创建项目；总览和项目筛选中显示为“（未登记）”。
- 自动登记不会伪造路径：`root` 不存在、`code_prefix` 重复或不是字母时明确拒绝（400 `invalid_project`）。AI 客户端应从当前工作目录/Git 顶层取得真实 `root` 后再提交。

设置接口：`GET /api/settings` 读取，`PATCH /api/settings`（需要 `X-ProjectHub: 1`）写入 `{"task_policy": {"allow_unregistered_projects": true}}`；`allow_desktop_notifications` 控制新的桌面弹窗，默认 `true`。

新建任务弹层打开时会重新读取策略：开启时项目下拉末尾出现「（无项目）」，允许空 `project_id`；关闭时没有该项，前端会要求选择已登记项目。若弹层打开后策略被另一端改变，服务端仍按最新策略校验；拒绝时返回 400 `project_required`，弹层保持打开、已填字段保留。自动登记只在任务字段校验通过后写配置；建单失败会回滚本次新增的项目，不留下任务或序号。

### 4.2 界面主题、帮助与最近更新

顶栏的「主题」支持**跟随系统 / 浅色 / 深色**。首次打开跟随系统；选择只保存在当前浏览器（`localStorage["projecthub.theme"]`），刷新后保留。跟随系统时会监听系统配色变化并即时切换；页面在样式表加载前按已保存偏好设置根元素主题，避免先闪一套颜色。

「帮助」按钮打开关于面板：在线时显示当前实例的 health 版本与 `root_dir`，并给出 README 入口；服务不可连接时明确显示“版本暂不可读”，不编造版本。

总览「最近更新」右侧可以：

- 手动输入显示条数，范围 **1–99**；留空或输入非法值时恢复上一次有效值。
- 选择「全部」或固定某个项目；固定后只显示该项目的最新任务。
- 两个偏好都保存在当前浏览器，刷新后保留。

### 4.3 一键清理已完成任务

任务页的「清理已完成（N）」按钮只在存在已完成任务时显示。点击后弹一次确认，确认后逐一逻辑删除当前所有「已完成」任务；编号、历史报告和数据库行保留，不能在前端撤销。删除过程中按钮禁用，结束后刷新列表、统计和按钮数量；部分失败会列出失败任务。

### 4.4 任务状态的彩色显示

任务表格的状态列使用与总览一致的颜色：进行中蓝色、待审查黄色、已完成绿色、阻塞红色、待体验青色、待核实紫色；待执行/待规划为中性色。它仍是一个下拉框，点击即可改状态，颜色和下拉箭头会随状态即时变化；状态不是只靠颜色区分，文字同时保留。

### 4.5 协作层：修改范围、讨论与测试复用

任务详情新增三块协作信息，API 与 DSH 客户端都已接通。

**修改范围**：每个任务可声明一个或多个仓库内路径（文件或目录）。登记前服务端会规范化路径（拒绝绝对路径、盘符、`..` 与 NUL，按大小写不敏感比较），并在同一个 SQLite 写事务里检查同项目同仓库的活动范围：相同文件、目录包含、父子目录都会阻塞，返回 409 `scope_conflict` 与冲突任务/路径。仓库标识是 `项目ID:仓库ID`；同一仓库的不同 worktree 仍视为同一仓库并标记 `worktree_merge_risk`，避免两个 worktree 的改动在合并时冲突。

- 旧任务迁移为 `scope_policy=legacy`，不强制补范围，仍可原方式领取。
- 新任务可用 `scope_policy=required`；required 任务没有范围时领取返回 409 `scope_required`，不会把“没有范围”当成“没有冲突”。
- 范围只阻塞其他任务同时修改同一处，不代表自动合并；掉线或超时只会标记 `needs_review`，不会自动释放，只有任务负责人或用户可以释放。
- 领取成功后保存开工快照（声明范围涉及文件的 SHA-256 manifest，以及 Git 仓库的 `HEAD`）。回交时对比当前 manifest，声明范围外的改动默认返回 409 `scope_violation` 并列出路径；确认后显式传 `allow_out_of_scope=true` 与原因才放行，放行原因会写入备注/报告。没有快照的旧任务沿用原回交行为。

**讨论**：任务详情可发表 `question` / `blocker` / `handoff` 三类短留言，记录作者、时间和可选关联任务，只限同项目。留言只是协作信息，不授予执行权，也不会唤醒 Agent。

**测试复用**：每个项目可登记常用验证命令与集成负责人。每次验证记录命令、项目快照摘要、环境摘要（OS/Python/依赖锁）、结果、证据路径与证据 SHA-256。只有命令、输入快照、环境、通过结果与证据摘要全部一致，才标记为“可复用”；任一变化都显示“需重跑”。Hub 不执行命令、不调度测试，只在合并后由负责人做一轮集成验证。

### 4.6 交流栏编辑与审查快照

- 任务详情「讨论」区分「用户（你）」与「Agent · DSH」署名；用户可发布并编辑自己的留言，Agent 原文只读。
- 编辑使用 `expected_updated_at` 条件更新；冲突时保留输入并提示，刷新不会清空未发送草稿。
- 标准审查档不仅要求授权时列出检查命令，还要求回交时提交实际执行结果；只有计划没有结果会被拒绝（`review_requires_results`）。
- 测试复用快照不再跳过大于 2MB 的输入文件；无法完整确认时快照标记不完整，结果一律「需重跑」。

### 4.7 执行 Agent 注册表

执行者不再只认四个内置值，设置页可以维护一个可用的 Agent 名单。

- 内置 `DSH`、`Codex`、`人工`、`未指派`，以及 `MiniMax`、`Claude`、`Gemini`、`Grok`、`Copilot`。除 DSH/Codex 外均标记为 `mode=manual`：可按人工交接执行，Hub 不会自动调用模型；缺少原生执行连接时显示「人工交接」，这只表示分工，不授予领取或回交权限。
- 设置页「执行 Agent」可新增自定义 Agent（显示名 1–40 字符，可选用途说明）、改名、停用/启用；内置项不可改名或停用。自定义项的稳定 ID 形如 `agent-xxxxxxxx`，配置里保存，改名不会断历史任务。
- 任务列表、详情、筛选和新建/编辑下拉都会显示注册表名称；停用项不再用于新建或改派，但历史任务仍可读、可筛选，仍可保存其他字段（负责人保持不变）。
- 配置在 `config/projects.json` 的 `agents` 数组；缺省时自动使用内置名单。`GET/POST /api/agents`、`PATCH /api/agents/{id}` 提供同样的能力，写接口需要 `X-ProjectHub: 1`。

### 4.8 Agent 协作轻量化：start → 实际工作 → finish

- 任务创建支持可选交付模式：`POST /api/tasks` 传 `review_tier` 为 `lightweight`（轻量）或 `standard`（正式），也接受 `delivery_mode` 别名（`formal` / `正式` / `轻量`）。省略时沿用旧行为，继续继承项目默认；旧任务不被改写。`PATCH /api/tasks/{id}` 同样支持并保留 `expected_revision` 条件校验；`GET /api/tasks/{id}` 增加解析后的 `delivery_mode` / `delivery_label`，项目接口返回 `review_tier`。网页新建任务弹层提供“轻量 / 正式”选择并默认跟随当前项目的设置，详情展示实际模式。
- **轻量**用于小型修复、文案、美术微调：报告为“交付摘要”，只需简短摘要与必要验证。**正式**用于复杂开发、关键逻辑、发布验收：报告为“交付报告”，包含摘要、改动文件、检查结果、未验证项、证据与剩余风险，且至少一条 `--check` 必须是实际执行结果。两种模式都复用原 `review_tier`、范围、授权、项目隔离和并发保护，没有新增工作流配置系统。
- `projecthub_client.py` 新增 `start <任务号>`：一次完成端点发现/兼容检查、项目目录匹配、执行者核对、状态/revision/范围/授权校验、条件认领并读回，输出精简任务简报。`finish <任务号> --summary ...` 自动生成报告、保存并复用幂等 operation ID、条件回交并复读为「待审查」，成功只输出任务号、状态与报告路径。只回交待审查，绝不自动标已完成；未运行的测试只能写 `--unverified`，不能当作通过。
- 新版客户端的幂等记录在用户级端点目录旁 `client-state`，按实例/任务/实际目录/执行者隔离并用进程锁串行化；响应丢失会先读回，未确认时原样重跑复用既有 ID。`claim`、`report`、`approve`、`scopes` 等旧 CLI/API、手动操作、跨平台路径与同卡返工历史全部保留。

### 4.9 任务行直接完成与批量完成待审查

- 点击任务行的「直接完成」仍在本地先乐观更新，并用 `expected_revision` + `expected_status` 条件写入，成功后 10 秒内可逐项撤回；**不再把焦点移到已完成行，也不会自动滚回或跳转到该任务**，连续处理多行时列表视口保持在原位置。
- 任务页「全部完成待审查（N）」按钮只在存在待审查任务时显示。点击后读取全部项目、未归档、未删除的待审查任务清单；默认全部勾选，可取消勾选需要保留的任务，或用「全部保留 / 全选」快速调整。摘要实时显示“将标记完成 X 个、保留 Y 个待审查”。
- 确认后只对仍勾选的任务逐个条件更新为「已完成」，继续校验状态与 revision；外部修改冲突的项不会被覆盖，会留在待审查并报告失败任务。成功项沿用同一套 10 秒逐项撤回；不会自动标其他状态任务为完成。

## 5. AI-HANDOFF 适配方式

ProjectHub 不新建一套交接系统，只做适配。

### 5.1 读取

- 扫描每个项目 `handoff_dir` 下的 `requests/` 与 `archive/` 子目录（跳过 `.` 开头的临时目录）。
- 也读取 `handoff_files` 中登记的单文件简报。
- 解析：
  - `STATUS.md` 的 `State:`；
  - `RETURN_TO_DSH.md` 的 `Report-State:`；
  - `REQUEST.md` 的第一个 `#` 标题；
  - `SNAPSHOT.md` 的 `Branch:` / `HEAD:` / `Worktree at capture:`；
  - `evidence/` 里的非隐藏文件数量。
- 状态映射：`DRAFT→待规划`、`READY_FOR_CODEX→待执行`、`IN_CODEX→进行中`、`READY_FOR_DSH→待审查`、`CLOSED→已完成`；只有 `Report-State: COMPLETE` 而没有状态文件时判 `待审查`；两者都没有则 `待核实`。**不会仅凭目录存在就判“进行中”。**

若项目的交接格式不同，适配器会按真实文件结构解析；无法识别的记录标为“待核实”，不会伪造状态。

### 5.2 去重与关联

- 目录型任务包用**项目 ID + 包名**（`pkg:yyyyMMdd-...`）识别，`requests/` 移到 `archive/` 后身份不变；同一包暂时同时出现在两个目录时只保留一条（`requests/` 优先，另一个路径记在 `duplicate_paths`）。
- 单文件简报没有包名，用**项目 ID + 规范化绝对路径**（`file:...`）识别。
- 数据库对 `(project_id, identity_key)` 建唯一索引；同步和单条导入共用这套身份规则。
- 已导入任务按 `handoff_id` 关联；归档移动后自动把 `source_handoff` 更新到当前路径，任务 ID、人工状态、备注不变。报告路径迟到时自动补链接，但不会覆盖人工登记的另一份报告。
- 文件链接只指向真实存在的本地文件；不存在时显示“文件不存在”，不生成假链接。
- 同步只写 ProjectHub 自己的数据库，**不改原文件**。

旧库升级在服务启动时自动执行（`Database.init()`）：只增加 `tasks.deleted_at`、`tasks.revision`、`tasks.report_operation_id`、`tasks.report_summary`、`tasks.report_digest`、`tasks.claim_operation_id`、`handoffs.identity_key` 和冲突表，并按包名/路径回填身份；原有 `handoff_id`、任务 ID、人工状态和备注全部保留。`user_version` 升到 5。若历史记录出现同一项目下身份冲突，冲突记录会留在 `handoff_conflicts` 表中待人工核对，`/api/health` 返回未解决数量。升级前建议先跑一次 `scripts\backup.ps1`。

旧库已经存在重复历史记录时，同步不会中断：

- 同一项目、同一交接身份存在未解决冲突的包会被**跳过**，其余交接照常扫描、导入和刷新；
- 同步结果返回 `conflicts`、`conflict_count`、`skipped_conflicts`，交接记录页顶部显示涉及的项目、身份、两条历史路径及其关联任务；
- 单条导入冲突包会返回 409 `handoff_conflict`，不会写入任何记录，也不会改任务；
- 系统不自动猜测归并方式，两条历史记录、原任务关联、人工状态和备注都保留，交由用户核对后处理。持续存在的冲突会在每次同步中重复提示，而不是悄悄消失。

### 5.3 生成新请求

只有项目的 `handoff_dir`、模板目录、`REQUEST_TEMPLATE.md`、`RETURN_TEMPLATE.md` 都存在，且至少有一个 Git 仓库时，面板才允许“生成 AI-HANDOFF 请求”。

生成规则沿用现有机制：

1. 主仓工作区必须干净；脏则返回 409，并列出变更数量与前 10 项（与项目自己的交接生成脚本规则一致）。
2. 目录 ID 用 UTC 时间 `yyyyMMdd-HHmmssfff-<12 位 hex>`。
3. 先在 `requests/.<id>.pending` 组装，成功后原子改名；失败会删除临时目录，不留半成品。
4. 写 `REQUEST.md`（替换模板 `{{ID}}` / `{{TITLE}}`，末尾附 ProjectHub 任务 ID、项目、优先级、执行者、描述）、`RETURN_TO_DSH.md`、`STATUS.md`（初始 `State: DRAFT`）、`SNAPSHOT.md`（分支、HEAD、干净状态、最近 8 条提交）、`evidence/.gitkeep`。
5. **不修改** `templates/` 下的任何原模板，也不改写历史请求。

## 6. 备份与恢复

备份（服务运行中也可以执行，使用 SQLite 在线备份 API）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\backup.ps1
```

输出：

```text
backups\<yyyyMMdd-HHmmss>\
├── projecthub.db
└── projects.json
```

指定输出根目录：

```powershell
powershell -File scripts\backup.ps1 -OutDir D:\Backups\ProjectHub
```

恢复：

1. 停止 ProjectHub 服务（`Ctrl+C` 或 `scripts\stop.ps1`）。
2. 把备份的 `projecthub.db` 覆盖回 `data\projecthub.db`。
3. 把备份的 `projects.json` 覆盖回 `config\projects.json`（如果路径配置也要回滚）。
4. 重新启动。

备份只包含数据库与配置，不包含各项目的源码、AI-HANDOFF 文件、日志；这些请按各项目自己的方式备份。

## 7. HTTP API

读接口：

```text
GET /api/health
GET /api/overview
GET /api/projects
GET /api/projects/{id}
GET /api/tasks?project_id=&status=&priority=&agent=&q=&limit=&offset=
GET /api/tasks/{id}
GET /api/handoffs?project_id=
GET /api/file?path=<absolute path>
```

`GET /api/health` 返回 `app/version/instance_id/root_dir/pid/database/config/reports_dir/projects`。`root_dir` 与 `config` 是实例身份：启动器用它确认“这个端口上的服务是不是当前解压目录”，不能只看“它是 ProjectHub”。`GET /api/handoffs` 还会返回未解决冲突：`conflicts`（含涉及的历史路径与任务）、`conflict_count`。`POST /api/handoffs/sync` 返回 `scanned/imported/updated/existing/skipped_conflicts/conflict_count/conflicts`。

写接口（必须带 `X-ProjectHub: 1`；除 DELETE 外还需 `Content-Type: application/json`）：

```text
POST   /api/tasks               # 创建；未知项目可按策略拒绝或带 project 元数据自动登记
PATCH  /api/tasks/{id}          # 可带 expected_revision 做条件更新
DELETE /api/tasks/{id}          # 逻辑删除
POST   /api/tasks/{id}/claim    # 条件领取，operation_id 必填
POST   /api/tasks/{id}/rework   # 待审查 → 需返工，原子保存返工内容
POST   /api/tasks/{id}/report   # 幂等回交；同 ID 不同摘要/已改报告返回 409
POST   /api/tasks/{id}/handoff
POST   /api/handoffs/sync
POST   /api/handoffs/{handoff_id}/import
GET /api/settings            # 读取 task_policy 与执行 Agent 名单
PATCH  /api/settings            # 修改 task_policy（需要 X-ProjectHub: 1）
GET    /api/agents              # 执行 Agent 注册表
POST   /api/agents              # 新增自定义 Agent
PATCH  /api/agents/{id}         # 改名或启停自定义 Agent
GET    /api/tasks/{id}/scopes
POST   /api/tasks/{id}/scopes/check|register|release
GET    /api/tasks/{id}/comments
POST   /api/tasks/{id}/comments
GET    /api/tasks/{id}/verifications
POST   /api/tasks/{id}/verifications
GET    /api/projects/{id}/test-commands
POST   /api/projects/{id}/test-commands
POST   /api/projects/{id}/verification-owner
```

条件写入契约（1.4.0 起）：

- 每个任务有单调递增的 `revision`（初始 0，每次成功写入 +1）。
- `PATCH /api/tasks/{id}` 可带 `expected_revision`；服务端在同一个写事务里比对，不一致返回 409 `version_conflict`，`details.current_revision` 与 `details.task` 给出当前值。不带该字段时保持旧行为。
- `POST /api/tasks/{id}/claim`，body `{"expected_revision": n, "agent": "DSH", "operation_id": "<稳定标识>"}`：事务内校验任务未删除、状态属于 `待规划/待执行/阻塞`、执行者属于 `DSH/未指派`、版本一致；成功后置 `进行中`、`assigned_agent=DSH`、`claim_operation_id=<标识>`、`revision+1`。冲突码：`already_claimed`、`not_assignable`、`invalid_state`、`version_conflict`。只有同一 `operation_id` 的重试返回 `duplicate: true`，不再写库；同 agent 但换了新 id 视为并发领取，返回 409 `already_claimed`。客户端**必须显式传唯一 operation_id**，不能再由“任务号+revision”自动生成，否则两个客户端会撞成同一个幂等键。
- `POST /api/tasks/{id}/rework`，body `{"note", "expected_revision"}`：只允许从 `待审查` 退回 `需返工`；退回后用户可在详情里点「编辑」手动改写当前返工要求（`PATCH /api/tasks/{id}` 带 `rework_note` 与 `expected_revision`，仅 `需返工` 状态允许，去空白必填、≤4000 字、`revision+1`）；`note` 去空白后必填（≤4000 字），与状态在同一事务保存，执行者不变，`revision+1`。重新领取必须使用新的 `operation_id`（复用上一轮的返回 409 `operation_reused`）；回交时返工内容移入 `notes` 历史并清空当前返工栏，原任务号、描述与旧报告保留。
- `POST /api/tasks/{id}/report`，body `{"operation_id", "expected_revision", "summary", "report_path", "evidence": [...], "status": "待审查", "note"}`：同一 `operation_id` 且摘要、报告路径、报告文件 SHA-256 全部一致时幂等（返回已存在结果，`duplicate: true`）；摘要不同、路径不同或已受理报告被改动则返回 409 `report_operation_conflict`，不改文件、不改备注。版本不符 409；`已完成/已取消` 不可回交；`report_path` 与 `evidence` 必须真实存在且位于允许读取的目录（项目根/文档/交接目录/`data/reports`）。成功后写 `report_path`、在 `notes` 追加结构化回交块、置 `待审查`、`revision+1`，不覆盖旧备注。
- 运行端点记录：服务成功监听后原子写入 `%LOCALAPPDATA%\ProjectHub\run-endpoint.json`（`PROJECTHUB_ENDPOINT` 可覆盖路径；非 Windows 用 `~/.projecthub/`），字段含 `schema/app/version/instance_id/root_dir/host/port/url/pid/started_at/reports_dir`；同目录 `endpoints/<instance_id>.json` 另存每个实例一份，便于识别多开；服务退出时只删除本实例记录。`scripts\stop.ps1` 在停止本目录实例后也会按 `instance_id` 清理这两处记录（只删属于该实例的，保留其他实例），无监听时也会清理本目录遗留的死记录。客户端扫描两处、按 URL 去重，发现多个可连实例时报告 `multi_instance` 并要求用户用 `--endpoint` 指定，不自动挑选。
- 回交报告与证据默认放在 `data\reports\<任务号>\`（已被 `.gitignore` 忽略）。
- `POST /api/tasks/{id}/approve`（1.5.2 / schema 7），body `{"project_id", "workspace", "git_root", "expected_revision", "scope": {"summary", "changed_files", "tests", "report_path", "risks"}}`：把用户确认过的预览固化成 approval（实例、任务、项目、规范化工作区、Git 根、revision、范围）。claim/report 可带 `approval_id + workspace + instance_id`：服务端校验实例/项目/任务/工作区一致、回交版本链连续；外部更新返回 `approval_stale`，未领取先回交返回 `approval_unclaimed`。项目可配 `review_tier`（默认 `lightweight`，可 `standard`；standard 要求范围 tests/checks 非空，否则 `review_requires_checks`），任务也可用 `review_tier` 加严。

错误统一为：

```json
{"ok": false, "error": {"code": "dirty_worktree", "message": "…", "details": {}}}
```

写接口要求自定义头，是为了挡住浏览器里跨站表单/简单请求的误触发；这不是完整的鉴权，服务仍只应在回环地址使用。

## 8. 测试

```powershell
cd <ProjectHub 目录>
python -m unittest discover -s tests -v
```

测试使用临时目录里的假工作区（临时 Git 仓库、临时配置、临时数据库、临时 HTTP 端口），不会碰真实项目、真实交接目录或 `data\projecthub.db`；覆盖 Git 索引只读、归档身份去重、迟到报告、逻辑删除、旧库迁移和面板 A–E 用例。结果见 `docs/PROJECT_HUB_PHASE1_TEST_REPORT.md`。

## 9. 常见错误

| 现象 | 原因 / 处理 |
| --- | --- |
| 启动提示“未找到 Python 3.10+” | 安装 Python 并勾选 PATH；或设置 `PROJECTHUB_PYTHON=D:\Python314\python.exe` |
| 启动提示“端口已被占用” | 快捷方式/`launch.ps1` 会自动改用后面的空闲端口并记录到 `logs\instance.json`；显式 `-Port` 不自动改端口，换一个端口，或先用本目录的 `stop.ps1` 停掉当前实例 |
| 双击快捷方式后看到的是另一套安装的数据 | 确认快捷方式指向当前解压目录的 `scripts\launch.ps1`；新版启动器会比对 `root_dir`，端口冲突时改用新端口，不再打开另一套实例 |
| 端口被另一套安装占用 | 本目录用 `launch.ps1` 会另起端口；`stop.ps1` 只停当前目录的 `src\server.py`，不会误停另一套 |
| 启动提示“config\projects.json 不是合法 JSON” | JSON 里反斜杠要写成 `\\`；用编辑器校验 |
| 页面显示“待配置” | 该项目 `root` 不存在或没有仓库/文档/交接目录；按实际路径修正 `projects.json` |
| 页面显示“还没有登记任何项目” | 从 `config\projects.example.json` 复制一份 `projects.json`，填入项目后重启 |
| Git 状态显示“读取失败” | Git 未安装、路径不是仓库或权限不足；错误信息会显示在卡片上 |
| 项目显示“非 Git 仓库” | 该路径确实没有 `.git`，不是 bug；可以登记其他仓库或忽略 |
| 生成交接请求返回 409 `dirty_worktree` | 主仓有未提交改动；先按项目流程提交，再生成 |
| 导入交接返回 409 `handoff_conflict` | 该包在历史库里有重复身份记录；按交接页顶部提示人工核对，系统不会自动归并 |
| 文件链接返回 403 | 路径不在登记的项目根/文档/交接目录内，或命中 `.git` / 密钥文件拦截 |
| 修改状态后刷新丢失 | 检查 `data\projecthub.db` 是否可写；看 `logs\server.log` |
| 页面数据不更新 | 点右上角“刷新”；浏览器按 `Ctrl+F5` 绕过缓存 |
| 快捷方式双击后没打开页面 | 看 `logs\launcher.log` / `logs\launcher-error.log`；也可先手动运行 `start.ps1` 看报错 |
| PowerShell 报脚本语法错误 | `.ps1` 必须保存为 **UTF-8 with BOM**（Windows PowerShell 5.1 才能正确读中文） |

日志：`logs\server.log`（2 MB 轮转，保留 3 份）。快捷方式启动时另有 `logs\launcher.log` 与 `logs\launcher-error.log`。

## 10. Windows 分发包

在当前机器上制作 ZIP：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-dist.ps1
```

输出 `dist\ProjectHub-<版本>-win.zip`，包内同时生成 `DIST_MANIFEST.txt`（文件清单与 SHA-256）。

当前 1.7.0 正式包：`dist\ProjectHub-1.7.0-win.zip`（41 个条目，含 `LICENSE` 与 `DIST_MANIFEST.txt`）。最终字节数与 SHA-256 以 GitHub Release 页和交付报告为准；包内 `DIST_MANIFEST.txt` 列出 40 个文件的哈希与大小，可逐项复核。上一版 1.6.0 正式包保留为 `ProjectHub-1.6.0-win.zip`；旧 1.5.5 包保留为 `ProjectHub-1.5.5-win.zip`；更早的 1.5.4 包保留为 `ProjectHub-1.5.4-win-pre-0018.zip`，rc1 保留为 `ProjectHub-1.5.4-win-rc1.zip`。分发清单只包含通用代码、页面、启动/停止/快捷方式/备份脚本、示例配置、README、MIT `LICENSE`、测试，以及 `dsh-skill\projecthub`（DSH skill、主 `SKILL.md`、按需 `APPENDIX.md`、安装脚本与测试），**不包含**：

- 本机 `config\projects.json`
- `data\`、`logs\`、`backups\`、`dist\`
- `docs\` 里的历史报告
- 任何已有 `.lnk`
- `__pycache__`、临时文件

安装步骤：

1. 把 ZIP 解压到一个独立目录（路径可以包含空格）。
2. 复制示例配置：`Copy-Item config\projects.example.json config\projects.json`。
3. 编辑 `config\projects.json`，把 `example` 项目换成自己的项目路径；不需要的项目可以删掉，`projects` 允许为空数组。
4. 启动：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start.ps1`。
5. 生成指向该解压目录的快捷方式：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\create-shortcut.ps1`。`launch.ps1` 以自身所在目录为根目录，所以不同解压目录各自启动各自的实例；如果 8765 已被另一套安装占用，当前目录会自动换用后面的空闲端口，并把实际端口写进 `logs\instance.json`。
6. 停止：`scripts\stop.ps1`，或在启动窗口按 `Ctrl+C`。`stop.ps1` 只停当前解压目录的实例。

分发包在 Windows 11 + Python 3.14.9 上制作和验证；其他 Windows 机器需要 Python 3.10+，跨机器验证尚未覆盖。

## 11. DSH 集成（projecthub skill）

`dsh-skill\projecthub\` 是给 DeepSeek Harness 用的通用 skill，不绑定具体项目路径：

- `SKILL.md`：短主 Skill，明确只读、显式交办后的 `start`、实际完成后的 `finish` 与冲突处理；日常只加载这一份。
- `APPENDIX.md`：按需阅读的附录，收纳复杂参数、旧接口兼容、建卡规则、错误处理与返工编辑。
- `scripts\projecthub_client.py`：仅标准库的客户端（发现端点、按 cwd + Git top 匹配项目、只读预览；新版一次 start/finish 及保留的旧 claim/report 接口）。
- `scripts\install.ps1` / `uninstall.ps1`：安装到 `%USERPROFILE%\.dsh\skills\projecthub`（可用 `-Dest` 指定其他 skill 根）；卸载只删这个目录。
- `tests\test_projecthub_client.py` / `tests\test_lightweight_flow.py`：旧接口与新版交付流的假 Hub 单元测试。
- `tests\e2e_delivery.py`：隔离真实 Hub 的 start→工作→finish、幂等、并发、不可达、两种模式、授权、范围与返工验收。

安装（在解压目录执行一次）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File dsh-skill\projecthub\scripts\install.ps1
```

安装后在 DSH 会话里直接说“看看 ProjectHub 有什么任务”“开始处理 AL-0001”即可；skill 只用自然语言触发，不需要斜杠命令。详细用法与排障见 `dsh-skill\projecthub\README.md`。

安全边界：只连本机回环端点（`PROJECTHUB_ENDPOINT` / 端点记录 / 默认 8765），不跟随重定向、不走代理、不扫描端口；项目匹配冲突（无匹配、多匹配、跨项目、仓库不在登记范围、仓库身份变化）时停止并请用户指定，不写状态、不改代码；领取/回交都走带 `expected_revision` 与稳定 `operation_id` 的服务端事务，失败不盲目重试。

本轮只交付“会话内按需读取/领取/回交”；后台轮询、自动接单、跨会话常驻不在范围内。

## 12. 边界

已实现：任意项目登记、只读 Git、多仓库、SQLite 任务、状态修改、AI-HANDOFF 只读同步与请求生成、文件链接、桌面快捷方式、备份、测试。

**不包含**：自动启动 DSH / Codex、Agent 自动分配、多 Agent 并行调度、远程同步、手机访问、额度监控、复杂权限、定时开发。


## Windows 托盘入口（可选）

在 ProjectHub 目录运行 `powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\create-shortcut.ps1 -Tray`，创建桌面快捷方式 `ProjectHub Tray`。**双击该快捷方式会立即在后台自动启动当前目录的本地服务，无需再点托盘图标**；随后可在通知区（可能在 `^` 里）找到青紫图标，单击或双击托盘打开管理面板或任务列表。启动托盘本身不自动打开浏览器；退出托盘不停止服务。普通 `ProjectHub.lnk` 仍调用 `launch.ps1`，自动启动服务并打开浏览器。

- **开机自启选项**：右键托盘图标勾选「开机自启」。启用后在当前用户的 Windows `启动` 文件夹创建 `ProjectHub Tray.lnk`，指向当前目录的 `scripts\tray.ps1`；登录后托盘自动启动本地服务，不打开浏览器。再次点击取消勾选即移除该快捷方式。只影响当前用户、不需要管理员权限、不写注册表；默认关闭，升级或重开兼容旧托盘。
- 也可从命令行查看或切换同一选项：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\autostart.ps1`（status）、`-Action enable`、`-Action disable`。脚本只管理当前目录对应的 `ProjectHub Tray.lnk`；分发/移动项目目录后请重新设置。

## 13. 通知定位、归档、备份与设置（HUB-0010）

- **通知定位回执**：桌面通知点击只向本机 Hub 投递一条定位请求（带 notification_id），由唯一入口 `scripts/focus_task.vbs` → `focus_task.ps1` 打开页面；页面真正展示任务详情后才发送回执。同一 notification_id 未回执前重复点击复用同一请求；页面领取 30 秒未回执可被其他标签重领；失败标记为待手动打开，不自动重开。请求保存在 `data/focus-requests.json`。
- **托盘降级**：`scripts/tray.ps1` 增加「打开待查看任务（N）」，有未回执请求时出现在托盘菜单；点击打开 `#focus=<request_id>&task=<task_id>`。托盘只提示，不授予执行权。
- **用户级通知注册**：`scripts/register_toast.ps1` 写 HKCU 协议 `projecthub://` 与开始菜单 AUMID 快捷方式，协议入口使用 `wscript.exe //B`，不闪控制台；`scripts/unregister_toast.ps1` 只删这两项。带空格路径已在干净目录验证。
- **归档/恢复**：任务详情可归档或从归档恢复，保留编号、状态、报告；归档任务默认不出现在任务列表和最近更新，筛选栏勾选「归档区」查看；进行中任务拒绝归档（409 `task_in_progress`）。
- **最近更新快捷操作**：总览「最近更新」每条任务也可直接完成；完成后同一行出现「撤回（Ns）」，10 秒内可恢复原状态。任务页直接完成不转移焦点、不自动跳转；批量完成待审查的保留选择与逐项撤回见 4.9。
- **任务备份**：详情「备份任务」写 `data/backups/tasks/<backup_id>/backup.json` 与 `report.md`，记录任务快照、报告 SHA-256、缺失文件。任务页「备份记录」可预览并恢复；恢复总是创建新任务编号，原编号冲突也不覆盖，报告复制到新任务目录。
- **设置页**：顶栏「设置」集中安全策略、三个任务开关与「桌面弹出提醒」开关。轻量 = 允许无项目任务 + 允许 AI 授权删除；标准 = 关闭两项放行并要求新任务声明范围。设置写入 `config/projects.json` 的 `task_policy`。


## 14. 桌面弹出提醒（HUB-0017）

设置页新增「允许桌面弹出提醒」，写入 `task_policy.allow_desktop_notifications`，默认开启，升级不改变原有行为。

- 关闭只停止**新的** Windows 桌面弹窗和浏览器系统通知；页面内提醒、待审查状态、托盘「打开待查看任务」与手动打开都不受影响。
- 重新开启只提醒之后的新事件，不补关闭期间的历史。
- 保存即时生效，Hub 重启后保持；浏览器端每次 `loadSettings` 会重新读取。
- `notifyUser` 在进入桌面/系统通知分支前检查该开关，关闭时直接退回页面内提醒。


## 15. 删除来源提示（HUB-0018）

任务被逻辑删除后，新删除提醒按 `deleted_by` 三态显示：

- `manual`：标题「已删除任务」，来自界面单删或「删除所有已完成任务」。
- `AI`：标题「AI 已删除任务」，来自已授权的 AI 删除。
- 空/未知：标题「任务已删除」，正文追加「删除来源未记录」。不猜测来源，也不回写历史记录。

该规则只影响提示；`deleted_at`、`deleted_by` 与恢复逻辑不变。


## 16. 许可证与发布

ProjectHub 自有代码与脚本以 **MIT License** 发布，许可证全文见仓库根目录的 `LICENSE`。Copyright (c) 2026 ZeroYeanyi。

- 源码仓库：<https://github.com/ZEROYEANYI/AIProjectHub>
- 发布页：<https://github.com/ZEROYEANYI/AIProjectHub/releases>
- 正式包：`ProjectHub-1.7.0-win.zip`

分发包只包含 ProjectHub 自有代码、页面、脚本、示例配置、测试和 DSH Skill，不包含本机 `config/projects.json`、数据库、日志、备份、历史报告、凭据或本机绝对路径。第三方运行时（Python、Git、Windows PowerShell）不随包分发，仍按其自身许可证使用。
