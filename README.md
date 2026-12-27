# Token 轨迹 · Token Trace

[English](README.en.md) · [下载正式版](https://github.com/The-garden-of-sinner/token-trace/releases/latest) · [快速开始](#快速开始) · [功能](#功能) · [Agent 接入](#agent-接入) · [命令行](#命令行) · [API](docs/API.md)

**换个 AI 编程助手，接着上次的工作做。** 查清改了哪些文件、跑过哪些测试、哪段工具输出反复占用上下文。每条记录都能回到会话原文。

在本机只读查询 **WorkBuddy、Codex、ZCode、DeepSeek Harness、Antigravity** 的历史记录。Python 3.8+ 标准库即可运行，网页无需 JavaScript，磁盘索引默认关闭。

## 一分钟体验

**WorkBuddy 修了一个并发问题。Codex 接手时，能直接告诉你测试全过了吗？**

**免安装体验** · 打开[中文练习](docs/demo-handoff.html)或[英文练习](docs/demo-handoff.en.html)，点 GitHub 文件页右上角的[下载按钮](https://docs.github.com/en/repositories/working-with-files/using-files/downloading-files-from-github#downloading-a-single-file)，用浏览器打开保存的 HTML。约 11 KB，只有虚构记录，可以断网做完。

已有 uv 和 Git，可在任意目录运行这一条命令。uv 会联网下载并缓存 v2.3.0 的源码和运行环境。演示只用虚构的订单服务记录，不读取你的会话。

```bash
uvx --from git+https://github.com/The-garden-of-sinner/token-trace@v2.3.0 tt demo --handoff
```

也可以直接看下面的证据。你会先重跑测试，还是先查 CI 测了哪个提交？

| 请求 → 结果 | 当时做了什么 | 能确认什么 |
| --- | --- | --- |
| #54 → #55 | 跑并发测试 | `TestBatchGetConcurrent` 失败 |
| #57 → #58 | 修改 `internal/cache/lru.go` | 有对应的代码差异 |
| #62 → #63 | 执行 `go test ./... -race -count=1` | 本地输出显示通过 |
| #72 → #73 | 读取 CI 日志 | 日志仍有失败信息，需核对是哪次提交 |

<details>
<summary><strong>展开原始证据，看看下一步该查什么</strong></summary>

先查 CI 测了哪个提交。#63 说明本地测试输出显示通过，#73 还不能证明 CI 测的是这次修复。

第 55 块给出了最初的失败原因。

```text
--- FAIL: TestBatchGetConcurrent (0.12s)
    lru_test.go:118: expected single loader call, got 37
```

第 73 块是 `gh run view 18427 --log-failed` 读到的历史日志。其中一行是 `--- FAIL: TestBatchGetConcurrent (0.12s)`。先核对运行 18427 对应的提交，再判断修复是否通过 CI。日志里的失败也不能用来判断查看命令本身的退出状态。

**上下文压缩后，用户原来要求了什么？** 交接单在压缩点 #60 两侧标出用户请求。用 `tt demo --block 53` 找到合并并发请求和修复竞态的要求，`tt demo --block 61` 则要求补单测、跑全量。核对 #62 的实际命令和 #63 的本地输出，再看 #73 的 CI 日志。[按块号复现](docs/USAGE.md#压缩后找回用户要求和验证命令)

同一会话里，第 3 块的日志在第 60 块压缩前被多次带入上下文，占 Bash 返回累计携带量的 **75.2%**。这可以帮你决定先检查哪条命令。实际费用还取决于缓存命中和模型价格。

![一条日志约 3440 token，在 16 次有输入用量的调用中累计约 55040 token·次](docs/demo-carry.svg)

</details>

在 [15 个固定任务](docs/BENCHMARKS.md#交接时能否直接找到关键证据)中，`handoff` 直接列全必查块号的有 15 个，`brief` 有 13 个，只看最近 5 块有 6 个。样本用于开发回归，衡量证据覆盖，不代表真实任务成功率。

**试到哪一步了？** 欢迎[反馈一个卡点或省下的一步](https://github.com/The-garden-of-sinner/token-trace/issues/new?template=first-use.yml)。公开反馈只需描述现象，请勿粘贴真实会话、截图、日志或路径。

**已有源码，离线运行** · 在仓库目录使用 Python 3.8+。演示不需要账号，也不会启动服务。

```bash
python3 -B core/cli.py demo
python3 -B core/cli.py demo --handoff
python3 -B core/cli.py demo --relay
python3 -B core/cli.py demo --block 55
```

**想在浏览器里自己接手一次？** 在当前源码目录运行 `python3 -B core/cli.py demo --html handoff.html`，双击生成的文件。可以展开四组原文、选择下一步、核对压缩前后的用户要求，再试试用户中途叫停。文件只含虚构记录，不依赖本机服务或网络。v2.3.0 安装包不含这项练习。

**如果用户这时说「暂停上线」呢？** `demo --relay` 回放三个时机。投递前收到暂停要求，就不再投递。投递后用户先插话，就停下复核。若回执先到，下一次读取也能看到暂停要求。要判断 CI 是否通过，还得另查 `tt demo --block 73` 的失败日志。

Windows 可用 `py -3 -B core/cli.py demo`。交接单从 v2.3.0 提供，接力回放需要 v2.3.1 构建或本仓库源码。下载版本以 [GitHub Releases](https://github.com/The-garden-of-sinner/token-trace/releases) 为准。

已有 uv 时，在仓库根目录运行 `uvx --offline --no-cache --from . tt demo --handoff` 即可试用。希望在其他项目中使用 `tt`，可运行 `uv tool install --offline .` 或 `pipx install .`，详见[本地安装命令行工具](docs/USAGE.md#本地安装命令行工具)。

### 交接自己的任务

在项目目录运行 `tt handoff --here`。有多个会话时，先根据最后的操作和修改、验证记录选出 SID，再用 `tt handoff SID` 查看已完成、曾失败和待验证事项。每条附块号，便于核对原文。当前源码还支持 `--lang en`，可用英文查看候选列表和交接单。

源码入口为 `./start.sh q handoff --here` 或 `python3 -B core/cli.py handoff --here`。升级后先从新启动器打开一次应用。若仍在使用 v2.2.1，可用下方的 `sessions` 和 `brief` 组合。

也可以从会话概览打开「工作交接」，点块号查证，在只读文本框手动复制交接单。交接单含本机会话 ID 和部分文件名，请先预览再粘贴。

支持 stdio 的 Agent 可以选择[只读 MCP 接入](docs/USAGE.md#只读-mcp-接入)。先用 `tt mcp --demo` 连接虚构样本。真实模式由用户在启动时指定单个 SID，客户端不能通过 MCP 浏览全库或读取原始消息。

### 等另一个 Agent 完成本轮工作

**v2.3.1** 的命令和配套服务支持 `tt wait`。例如 WorkBuddy 想等 Codex 给出最终答复，可以先用 `tt sessions --here` 找到目标会话，再把下面一条命令交给后台任务执行。将 `SID` 换成完整会话 ID。

```bash
tt wait SID --reply --json
```

消息已经发出，运行上面的命令等当前轮。打算先开始守候、再发新消息时，加 `--next`。它会跳过首次读取时已经开始的轮次。命令只输出一次结果。核对 `data.status`、结束时间 `ended_at` 和 `final_reply`。默认不把静默当成完成，也不会中断目标 Agent。v2.3.0 安装包不含此命令。[查看来源支持、退出码和示例](docs/USAGE.md#等待一轮工作结束)

Codex 在恢复或压缩后仍可按原生轮次核对多个文件。子线程先结束不会让主任务提前报完成。宿主执行时间有限时，可先用 `tt wait SID --timeout 15 --reply --json`。超时拿到 `meta.wait_cursor` 后，用 `tt wait SID --cursor CURSOR --reply --json` 继续等原来的目标。希望通过 MCP 等待时，可在绑定会话的启动参数中显式加 `--with-wait`，通过 `tt_wait` 分次等待，不返回答复原文。

连续协作时，终态结果的 `meta.next_cursor` 可用于[接收下一轮](docs/USAGE.md#连续接收后续轮次)。想确认投递后原线程是否真的接到了任务，可用 `tt relay` 核对第一轮正式回执。它只读验收，投递和唤醒由宿主负责。

[真实案例 · WorkBuddy 与 Codex 一起排查首页日期](docs/RELAY.md#真实案例)。从后台等到了回执却没有继续对话，到接力修复跨日统计，再到 14 组公开数据核对。首页默认按调用日统计，起止选同一天即可核对完整月历。与公开接口对账时选「仅公开」。

## 快速开始

先安装 Python 3.8+，然后按系统选择安装包。

- **Windows**：下载 [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat)，双击运行。
- **Linux**：下载 [deb 包](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb) 并安装，运行 `token-trace`；也可从应用菜单启动。

在做过开发的项目目录里新开终端，用第一条命令返回的会话 ID 替换 `SID`。

```bash
tt sessions --here
tt brief SID
tt commands --sid SID --failed
tt waste --sid SID
```

服务启动后访问 `http://127.0.0.1:8765/`。若当前目录没有历史会话，试试 `tt sessions`。更多方式见[安装与启动](#安装与启动)。

## 功能

接续上次工作，核实修改和测试结果，再沿原始调用追查 Token 开销。

- **逐调用取证**：每次调用的 token、积分、缓存命中与携带的上下文块都可逐条展开；块可看全文，也可反查被哪些调用带过
- **工具与插件分析**：按工具统计调用次数与 token / 积分消耗，按 Shell 程序统计执行次数，还能查重复注入的内容和长期占用上下文的工具输出
- **上下文构成**：区分用户消息、后台任务、压缩摘要与子代理，压缩前原文可按关键字找回
- **开销核查**用 `tt waste --here --priority` 找到值得复查的原文块。调整工具用法后，用 `tt compare --here --days 7` 比较相邻两周的输入、缓存未命中和重试。
- **检索与取数**支持全文与块检索、时间筛选和排行。v2.3.1 的 31 个 JSON 端点支持轮次状态、交接、跨会话分析与 CSV / JSONL 导出。
- **隐私模式**：可在界面选择会话或工作区开启隐私模式，隐私内容在详情与 JSON API 中均屏蔽，关闭需输入本机密码。[设置密码与使用说明](docs/USAGE.md#隐私模式)

更多细节见 [docs/FEATURES.md](docs/FEATURES.md)。

![五个平台的本地会话索引、用量统计和工作区列表](docs/demo.png)

*会话索引截图来自 [虚构演示数据](scripts/make_demo.py)。[数据源](#数据源) · [架构](#架构) · [设计约束](#设计约束) · [双模式](#双模式) · [文档](#文档)*

## Agent 接入

`token-trace` 简称 **`tt`**。Agent 通过本机只读接口读取其他会话的记录，作为**跨会话、跨平台的共享上下文**。开启[隐私模式](docs/USAGE.md#隐私模式)的会话不会出现在查询结果里。

装好 [Agent 技能](#安装技能)后，直接说需求即可。

- **实例 1**：读取同一个平台的历史会话

  > 用 `tt` 读一下我上个月写工作报告 A 的会话，参考那个工作流程、资料和文风帮我写一下年度总结 B。

- **实例 2**：读取不同平台的任意会话，以使用 *Codex* 读取 *WorkBuddy* 会话为例

  > 用 `tt` 找出 WorkBuddy 在当前项目里修改缓存的会话。核对最后一次修改、本地测试和 CI 日志，列出还没验证的事项，附上块号。先不要改代码。

- **实例 3**：读取被压缩前的原始信息，找回模型“遗忘”的内容

  > 你没有备份修改之前的工作报告吗？用 `tt` 读本次会话历史找回一下。
  >
  > 为什么这次跑不通？用 `tt` 读一下第一次测试跑通的时候使用的命令，当时看看是咋做的。

也可用于**分析会话里花了什么、带了什么**：

- **实例 4**：分析 Harness 注入的冗余插件或技能

  > 用 `tt` 分析一下哪些插件我一直没用过、却一直在占我的上下文。

- **实例 5**：分析某个工具或技能的开销，帮助进行性能优化

  > 用 `tt` 分析一下 XXX 工具的调用情况和积分消耗，看看值不值得优化。

也可以在终端[用 `tt` 查会话](#用-tt-查会话)。服务已在运行时直接复用，没运行时在后台启动，不弹浏览器。默认 10 小时无访问后自动停止。

### 安装技能

支持 `SKILL.md` 的 Agent 可加载 [token-trace 技能](skills/token-trace/SKILL.md)。以下任选一种安装方式，路径以 *WorkBuddy* 的 `~/.workbuddy/skills/token-trace/` 为例。

- **从运行中的服务导出**：点击页眉右上角「设置 → 导出 Agent 技能」下载 `SKILL.md`，或执行：

  ```bash
  # Linux / macOS
  mkdir -p ~/.workbuddy/skills/token-trace && curl -fsSL "http://127.0.0.1:8765/skill" -o ~/.workbuddy/skills/token-trace/SKILL.md
  ```

  ```powershell
  # Windows PowerShell
  $d = "$env:USERPROFILE\.workbuddy\skills\token-trace"; New-Item -ItemType Directory -Force $d | Out-Null; Invoke-WebRequest "http://127.0.0.1:8765/skill" -OutFile "$d\SKILL.md"
  ```

- **Linux deb 或源码运行**：建立软链，升级后自动同步：

  ```bash
  ln -s /usr/share/token-trace/skills/token-trace ~/.workbuddy/skills/token-trace
  ln -s "$PWD/skills/token-trace" ~/.workbuddy/skills/token-trace
  ```

- **服务未运行时从 GitHub 获取**：将 `SKILL.md` 下载到对应目录：

  ```bash
  mkdir -p ~/.workbuddy/skills/token-trace && curl -fsSL "https://raw.githubusercontent.com/The-garden-of-sinner/token-trace/main/skills/token-trace/SKILL.md" -o ~/.workbuddy/skills/token-trace/SKILL.md
  ```

其他 Agent 的 skills 目录：*Codex* `~/.codex/skills/token-trace/`、*DSH* `~/.dsh/skills/token-trace/`、*Antigravity* `~/.gemini/antigravity/skills/token-trace/`。更多说明见 [docs/USAGE.md](docs/USAGE.md#agent-接入skill)。

## 架构

![Token 轨迹 · 架构图](docs/architecture.svg)

五个源经 `sources/bridge.py` 归一为同一套 `ctx[]` / `calls[]`。`trace_server.py` 承载入口、数据层与计算层，并将样式、HTML 视图、JSON 分析接口与 HTTP 路由拆分至 `server/` 内部子包；`gen_trace.py` 提供双模式共用的解析原语。见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 数据源

| 平台 | 默认读取位置 | 粒度 | 备注 |
| --- | --- | --- | --- |
| ***WorkBuddy*** | `~/.workbuddy/projects/**/*.jsonl` + `workbuddy.db` | 调用 / 上下文块 / 积分 / 压缩事件 | 主源，唯一有真实积分口径 |
| ***Codex*** | `~/.codex/sessions/**/rollout-*.jsonl[.zst]` 及 `archived_sessions/` | 调用 / 工具 / token | 多次 resume 按 `session_id` 合并去重 |
| ***ZCode*** | `~/.zcode/cli/db/db.sqlite`（+ `model-io-*.jsonl`） | 调用 / 工具 / token | 逐调用认 `model_usage`，`turn_usage` 交叉校验 |
| ***DSH*** | `~/.dsh/sessions/**/session.v4.jsonl.zstd` | 调用 / 消息块 / usage | 多帧 zstd，事件流到消息粒度 |
| ***Antigravity*** | `~/.gemini/antigravity/conversations/*.db`（+ `brain/<sid>/transcript_full.jsonl`） | 调用 / token / 工具 | protobuf 遥测；新会话读 transcript，旧会话回退 `gen_metadata` |

五个路径分别由 `WORKBUDDY_HOME`、`CODEX_HOME`、`ZCODE_HOME`、`DSH_HOME`、`AG_HOME` 覆盖。数据全程只读，单个源解析失败只跳过该源；未安装或无会话的平台在页面置灰。见 [docs/DATA.md](docs/DATA.md)。

## 设计约束

| 约束 | 做法 | 效果 |
| --- | --- | --- |
| 0 个 `<script>` | 服务端渲染完整一屏，展开折叠用 `<details>`，翻页与切换用 `<a href>` | 禁用脚本、`file://`、托管预览均可用 |
| 0 个第三方依赖 | 仅 Python 标准库；zstd 经 ctypes 调系统 libzstd，缺失时退命令行 | deb 仅声明 `python3 (>= 3.8)` |
| 0 次构建 | 直接运行仓库源码 | 改一行刷新即生效 |
| 默认不写盘 | 源数据只读，查询渲染不落缓存；可选 `--cache-db` 写独立 SQLite 缓存，默认关闭 | 仅隐私规则与密码写入本机配置 |
| 每请求一屏 | 正文不进列表，翻页、点块、看全文各一次请求 | 放大索引 400 会话仍 ≤ 200 KB（首页约 68–79 KB） |

热态响应 3–40 ms，见 [实测数据](docs/BENCHMARKS.md)。

## 安装与启动

会话数据全程只读，首次运行无需配置，只需 Python 3.8+ 与浏览器。

### Linux

deb 包（Debian / Ubuntu / 银河麒麟 / 统信 UOS / Deepin）：

```bash
curl -fLO "https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb"
sudo dpkg -i token-trace_all.deb
token-trace
```

`token-trace` 启动服务并打开浏览器。`token-trace status` 探活，`token-trace stop` 停止，`token-trace privacy-password` 管理隐私密码，`token-trace help` 查看用法，`TRACE_PORT=9000 token-trace` 换端口（未知参数会打印用法并以退出码 2 拒绝）。deb 附带 Agent 技能文件 `/usr/share/token-trace/skills/token-trace/SKILL.md`。

源码运行：

```bash
./start.sh                     # 启动并打开浏览器
./start.sh status              # 探活：0 运行中，1 未运行或端口异常
./start.sh stop                # 停止
./start.sh privacy-password    # 设置或更改隐私密码
./start.sh help                # 查看用法（未知参数返回退出码 2）
TRACE_PORT=9000 ./start.sh     # 换端口
TRACE_NO_BROWSER=1 ./start.sh  # 后台启动，不开浏览器
```

源码未变时复用现有服务；服务、解析器或价格表更新后再次启动会自动重启并加载新源码，文档改动不触发重启。克隆到新机器先运行 `./install-desktop.sh` 安装桌面图标。`start.sh` 仅依赖 Python 3.8+ 标准库（按 `TRACE_PYTHON` → `/usr/bin/python3` → `PATH` 发现解释器），探活与关停均由 `core/desktop.py` 直连 loopback 完成，不依赖 `curl`，关停旧实例走 `POST /shutdown`。[启动性能实测](token-trace-accelerate.md)

### Windows

下载[当前发行版](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat)后双击即可运行。也可以用 PowerShell 下载。

```powershell
Invoke-WebRequest "https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat" -OutFile TokenTrace.bat
.\TokenTrace.bat
```

首次双击会把程序装到 `%LOCALAPPDATA%\TokenTrace`，自动创建桌面和开始菜单快捷方式，无需管理员权限。新开终端就能用 `tt`。从源码打包可在仓库根目录运行 `python scripts/build_win_bat.py`，再双击 `dist\TokenTrace.bat`。

**从旧版升级**，直接双击新版文件即可。即使下载时改了文件名或换了目录，原来的桌面图标也会指向新版。已有配置保留，安装成功后可以删掉下载的副本。

双击新版时会检查并切换旧服务。**用 `tt` 查询不会重启服务**。找不到命令或快捷方式失效时，见 [Windows 安装与迁移](docs/USAGE.md#windows-安装与迁移)。

```powershell
.\TokenTrace.bat start         # 后台启动，不开浏览器
.\TokenTrace.bat status        # 查看运行状态
.\TokenTrace.bat stop          # 停止
.\TokenTrace.bat shortcut      # 修复快捷方式和 tt，不重启服务
```

源码运行需要 PowerShell 5.1+：

```powershell
.\windows\start.cmd                    # 启动并打开浏览器
.\windows\start.ps1 status             # 探活：0 运行中，1 未运行
.\windows\start.ps1 stop               # 停止
.\windows\start.ps1 restart            # 重启
.\windows\start.ps1 -Port 9000         # 换端口
.\windows\start.ps1 start -NoBrowser   # 后台启动，不开浏览器
.\windows\install-shortcut.ps1         # 注册源码版快捷方式和 tt 命令
```

数据目录默认 `%USERPROFILE%\.workbuddy`，可由 `-WorkBuddyHome` 或 `WORKBUDDY_HOME` 覆盖。

Release 附 `SHA256SUMS`，列出全部附件（含始终指向最新版的 `token-trace_all.deb`）。`.bat` 为文本脚本，不适用 Authenticode 签名，完整性靠哈希核对；只下载其中一个附件时用 `--ignore-missing`：

```bash
sha256sum -c --ignore-missing SHA256SUMS
```
```powershell
Get-FileHash .\TokenTrace.bat -Algorithm SHA256
```

> GitHub 不可达或本地代理失效时，页面「检查更新」与「下载到本地」会自动绕过失效代理并回退到公共镜像（`ghfast.top` / `gh-proxy.com`）。自定义镜像用 `TRACE_MIRROR=https://ghfast.top token-trace` 启动，手动下载可在 URL 前加镜像前缀。镜像由第三方提供，仅改变下载来源，`SHA256SUMS` 校验不变。

## 命令行

### 用 tt 查会话

Linux 和 Windows 都用 `tt`。从 Linux 源码目录运行时，把 `tt` 换成 `./start.sh q`。下面的 `SID` 换成搜索结果里的会话 ID，块号以 `59` 为例。

v2.3.0 支持 `tt handoff --here` 和 `tt handoff SID --json`。只想体验虚构会话，可用 `tt demo --handoff`。以下命令在 v2.2.1 上也可用。

```bash
tt sessions --here                       # 当前工作区最近的会话
tt search "连接池" --here --group        # 按会话列出命中片段
tt brief SID                             # 最近的需求、回答和操作记录
tt around SID 59                         # 块 #59 前后说了什么
tt commands --sid SID --failed           # 哪些命令执行失败
tt waste --here --days 7                 # 近 7 天有哪些重复操作
```

查其他项目用 `tt sessions --ws 工作区路径` 选定 SID，取 JSON 加 `--json`。各平台的命令入口和完整示例见 [Agent CLI](docs/USAGE.md#agent-cli)。

### 直接运行 Python

```bash
python3 trace_server.py                       # 启动服务，默认 http://127.0.0.1:8765/
python3 trace_server.py --port 9000 --warm    # 换端口并预解析会话
python3 trace_server.py --cache 4             # 限制已解析会话缓存数

python3 gen_trace.py                          # 静态模式：全部会话 → trace/
python3 gen_trace.py path/to/x.jsonl -o out.html
python3 gen_trace.py --all                    # 取消 150 次调用上限，正文仍截 3000 字
```

`Ctrl+C` 停止服务。端口、访问令牌、缓存、隐私等配置项与 JSON API 速查见 [docs/USAGE.md](docs/USAGE.md)。

## 双模式

| 维度 | 完整模式（推荐） | 静态模式（离线兜底） |
| --- | --- | --- |
| 入口 | `trace_server.py` + 浏览器 | `gen_trace.py` → `trace/index.html` |
| 内容 | 零截断 | 最近 150 次调用，每块 3000 字 |
| 前端负担 | 每屏 10–67 KB | 单页 1–4.6 MB |
| 搜索 / 筛选 / JSON API | 有 | 无 |
| 额外要求 | 本地起服务 | 无，`file://` 双击即开 |
| 适用 | 日常排查、看全文、脚本取数 | 分享、归档、无 Python 环境查看 |

双模式共用同一套解析原语，同一份数据的统计结果一致。

## 文档

| 文档 | 内容 |
| --- | --- |
| [docs/USAGE.md](docs/USAGE.md) | 页面导航、`tt` 命令速查、Windows 升级、Agent 技能安装与配置参数 |
| [docs/FEATURES.md](docs/FEATURES.md) | 全部功能与交互细节 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 四层职责与实现要点 |
| [docs/DATA.md](docs/DATA.md) | 数据源字段映射、token 与积分口径、压缩感知算法 |
| [docs/BENCHMARKS.md](docs/BENCHMARKS.md) | 解析耗时、页面体积、渲染帧率实测 |
| [docs/API.md](docs/API.md) | JSON 字段字典、时间戳量纲、取数范式与 Agent 接入前置 |
| [docs/LIMITS.md](docs/LIMITS.md) | 已知限制与适用边界 |
| [docs/RELEASE.md](docs/RELEASE.md) | deb / bat 产物构成、发版流程、版本历史 |
| [docs/MAINTENANCE.md](docs/MAINTENANCE.md) | 仓库内容、路由声明、自检项 |
| [skills/token-trace/SKILL.md](skills/token-trace/SKILL.md) | Agent 接入技能 |

## License

[MITNC-1.0](LICENSE)：保留 MIT 式宽松授权，排除 Anthropic 及其关联方；属 source-available，非 OSI 开源许可证。
