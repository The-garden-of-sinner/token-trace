# Token 轨迹

把本机的 AI 编程会话还原成**逐次调用的 token 轨迹**：每一次调用花了多少积分或多少钱、带上了哪些上下文、缓存命中到哪里，都能逐条回溯到原文。

支持 **WorkBuddy / Codex / ZCode / DeepSeek Harness / Antigravity** 五个数据源，提供两种模式（浏览器里的完整模式、可拷走的静态页）。**页面零 JavaScript，读取会话只依赖 Python 3.8+ 标准库。** Linux 有 deb 包与桌面图标（银河麒麟 V10 SP1 / 兆芯集显实测），Windows 是单文件 `.bat`。

![会话索引](docs/demo.png)

*会话索引：五个平台的切换、按平台拆分的输入 token 环、近三个月的月历热力图、工作区递归关系与会话列表。截图数据由 `scripts/make_demo.py` 虚构生成，模型 ID 为平台公开标识，不含任何真实用户数据。*

![Python](https://img.shields.io/badge/python-3.8%2B-blue) ![Harness](https://img.shields.io/badge/harness-5%20platforms-6f42c1) ![Frontend](https://img.shields.io/badge/frontend-0%20script-brightgreen) ![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen) ![License](https://img.shields.io/badge/license-MITNC--1.0-green)

当前版本 **v2.1.19**。

## 快速开始

只需要 Python 3.8+（仅标准库）与任意浏览器；会话数据全程只读，默认从本机读取，首次运行无需配置。各平台读取路径见[支持的数据源](#支持的数据源)。

### Linux（deb / 源码）

Debian / Ubuntu / 银河麒麟 / 统信 UOS / Deepin：

```bash
V=2.1.19  # 换成 Release 页上的最新版本号
curl -fLO "https://github.com/The-garden-of-sinner/token-trace/releases/download/v$V/token-trace_${V}_all.deb"
sudo dpkg -i "token-trace_${V}_all.deb"
token-trace                     # 起服务并自动打开浏览器
```

装好后也可以从应用菜单点「Token 轨迹」。`dpkg` 不联网拉第三方包；`token-trace stop` 停止、`token-trace status` 探活（0=运行中）、`TRACE_PORT=9000 token-trace` 换端口。deb 里同时带一份 Agent 技能（`/usr/share/token-trace/skills/token-trace/SKILL.md`）。

源码运行（Python 3.8+）：

```bash
./start.sh                     # 后台起服务 → 等就绪 → 开浏览器
./start.sh status              # 探活：0=运行中，1=未运行 / 端口异常
./start.sh stop                # 停止
TRACE_PORT=9000 ./start.sh     # 换端口
TRACE_NO_BROWSER=1 ./start.sh  # 只起服务、不开浏览器（无头 / 自动化，幂等）
```

双击桌面图标或运行 `./start.sh` 时，运行源码没变会直接打开现有服务；更新服务、解析器或价格表后再次点击会自动重启并加载新源码（文档修改不触发重启）。克隆到新机器时先跑一次 `./install-desktop.sh`，它把 `token-trace.desktop` 模板里的 `@EXEC@` 替换成当前目录的 `start.sh` 绝对路径，再装到桌面与 `~/.local/share/applications/`。`start.sh` 使用系统 `python3 -B`，先监听本机端口再构建首页索引，关停旧实例走 `POST /shutdown`。[启动性能实测与复现](token-trace-accelerate.md)

### Windows（bat / 源码）

下载 `TokenTrace.bat` 双击即可；单文件自包含，放在任意目录都能运行。也可一行命令下载并启动：

```powershell
Invoke-WebRequest "https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat" -OutFile TokenTrace.bat
.\TokenTrace.bat
.\TokenTrace.bat shortcut       # 首次：创建带图标的桌面 / 开始菜单快捷方式
```

源码运行：

```powershell
.\windows\start.cmd                    # 双击或命令行，一键启动
.\windows\start.ps1 stop               # 停止
.\windows\start.ps1 restart            # 重启
.\windows\start.ps1 status             # 探活：退出码 0=运行中，1=未运行
.\windows\start.ps1 -Port 9000         # 换端口
.\windows\install-shortcut.ps1         # 首次：创建桌面 / 开始菜单快捷方式
```

数据目录默认 `%USERPROFILE%\.workbuddy`；客户端装在别处时用 `-WorkBuddyHome` 或环境变量 `WORKBUDDY_HOME` 覆盖。Windows 需要 PowerShell 5.1+（系统自带，仅启动器用到，核心 Python 文件不依赖）。

Release 还附 `SHA256SUMS`。`.bat` 是纯文本，Windows 不支持对它做 Authenticode 签名，完整性靠哈希清单核对：

```bash
sha256sum -c SHA256SUMS
```
```powershell
Get-FileHash .\TokenTrace.bat -Algorithm SHA256   # 与 SHA256SUMS 里的值比对
```

> **访问不了 GitHub 或本地代理失效**时，页面里的「检查更新」与「下载到本地」已内置自动绕过失效代理并回退到公共镜像（`ghfast.top` / `gh-proxy.com`）；如需指定自定义镜像，可用 `TRACE_MIRROR=https://ghfast.top token-trace` 启动。手动下载安装包时也可给下载 URL 加上镜像前缀，例如 `https://ghfast.top/https://github.com/.../token-trace_${V}_all.deb`。镜像由第三方提供，只改变下载来源，`SHA256SUMS` 校验照做。

## 把会话记录当作 Agent 之间的共享上下文

`token-trace` 最适合解决的是 **Agent 之间、会话之间上下文传递**：不用把整段历史复制进提示词，也不用把中间结论写成仓库里的 `.md`，让接手的 Agent 直接按需查询只读 JSON API 即可。

### Agent 接入：先探活，不要假设 8765 已在运行

下面示例默认服务已在 `http://127.0.0.1:8765` 运行；Agent 或脚本首次接入按顺序做四件事：

1. **端口与令牌**：端口取 `TRACE_PORT`（缺省 `8765`）；`TRACE_TOKEN` 非空时每个请求带 `Authorization: Bearer`。本机请求一律绕代理：curl 加 `--noproxy '*'`。
2. **探活**：`GET /api/health` 返回 200 且响应头 `Server: TokenTrace/` 才算本服务（只看 200 会把占用端口的其它程序误认成 token-trace）。
3. **没起再拉起**（无头、幂等，不弹浏览器）：Linux 源码 `TRACE_NO_BROWSER=1 ./start.sh`（状态用 `./start.sh status`），deb 安装版 `TRACE_NO_BROWSER=1 token-trace`（状态用 `token-trace status`），Windows 源码 `.\windows\start.ps1 start -NoBrowser`；Windows 单文件请用户双击 `TokenTrace.bat`。
4. **仍不通就停下报告用户**：端口可能被其它程序占用或令牌不符，不要擅自换端口另起实例（会重复扫描并与既有实例分叉隐私状态）。

完整步骤与各平台退出码见 [docs/API.md](docs/API.md) §2；服务无访问默认 10 小时后自动停止，长任务每次用前重新探活。支持 `SKILL.md` 的 Agent 可直接加载 [`skills/token-trace/SKILL.md`](skills/token-trace/SKILL.md)（安装方式见 [docs/USAGE.md](docs/USAGE.md)），其中固化了探活、无头拉起、常用端点与口径约束。

最常见的三类用法：

### 1 跨会话接续

在 WorkBuddy 里直接说：

> “Antigravity 做了个 XXX，你用 `http://127.0.0.1:8765` 的 token-trace 后端 API 读一下它怎么做的，然后接着往下改。”

接手 Agent 先按关键词和平台定位会话，再读摘要与明细节省上下文：

```bash
# 定位会话（src 可选 workbuddy / codex / zcode / dsh / antigravity）
curl "http://127.0.0.1:8765/api/search?q=订单索引&src=antigravity"
# 会话总览 + 逐轮摘要
curl "http://127.0.0.1:8765/api/s/<sid>"
curl "http://127.0.0.1:8765/api/s/<sid>/turns/1"
# 按需拉取关键输出或块原文
curl "http://127.0.0.1:8765/api/s/<sid>/outputs/<seq>?seg=0"
curl "http://127.0.0.1:8765/api/s/<sid>/blocks/<idx>?full=1"
```

### 2 跨 Agent 评审，不往仓库写 review 文档

例如让 DSH 审过 Antigravity 的改动后，审阅建议就留在 DSH 的会话里；后续 Agent 不必去找 `review.md`：

> “DSH 已经审过这批改动了，直接用 token-trace API 把这轮评审意见和指出的问题读出来，按意见改代码，别往仓库写 md。”

```bash
curl "http://127.0.0.1:8765/api/search?q=审阅&src=dsh"
curl "http://127.0.0.1:8765/api/find?q=建议&src=dsh"
curl "http://127.0.0.1:8765/api/s/<sid>/blocks/<idx>?full=1"
```

### 3 上下文被压缩后，找回原始实现与决策

自动压缩会把历史替换成摘要，模型当时只看到摘要；但原文块仍在索引里，可按关键字直接找回：

> “这个会话上下文被压缩过，用 token-trace 在会话 `<sid>` 里搜 XXX 的原始实现和当时怎么决定的，把原文找回来。”

```bash
# 在指定会话内按块检索（或跨会话 /api/search?q=...&scope=all）
curl "http://127.0.0.1:8765/api/find?q=XXX&sid=<sid>"
# 压缩点与前后可见字数对照，用于确认哪些内容被替换掉了
curl "http://127.0.0.1:8765/api/s/<sid>/compact"
```

全程走本机回环地址只读访问，无需云端中转；若某些工作区或会话已开启**隐私模式**，它们会自动从所有 JSON API 中屏蔽，不会在跨平台交接或评审读取时被其他 Agent 读到。

## 功能与设计

### 核心能力

- **逐条取证**：按工作区分组的会话索引；逐轮、逐调用回溯 usage / 积分 / 缓存命中边界 / 带上的块；每个块可看全文、可反查哪些调用带过它
- **压缩感知**：识别上下文压缩，只统计本次请求真正带上的块；压缩事件页把真实账单与修正前后口径并列
- **轮来源与子代理**：每轮标为「用户消息 / 后台任务 / 压缩摘要 / 系统注入 / 内部消息」；子会话优先按 `rootRequestId` 挂到父级
- **检索与聚合**：全库全文搜索、块检索、按工具与 shell 程序的聚合下钻、逐块 / 逐调用排行
- **概览图表**：平台输入 token 环、近三个月月历热力图、上下文五类构成与净变化、块面积地图
- **取数**：22 个 JSON 端点，统一 `{ok, data, meta}`；跨会话宽表、分组聚合、排行导出与字段字典，含 `credit` / `cost` / `is_sub`
- **页眉设置菜单**：零脚本的版本徽章与齿轮入口，集中放性能优化（静态 CSS 强缓存与 `/perf` 磁盘缓存）、检查更新（代理失效时自动经镜像）、当前页离线导出、重新扫描本地会话、GitHub Issue 反馈与服务停止
- **隐私模式**：可在首页为会话或工作区一键开启。隐私会话仅展示网页统计，详情和 JSON API 均屏蔽；关闭时需输入你在本机终端设置的密码。[设置密码与使用说明](docs/USAGE.md#隐私模式)

更多细节参阅 [docs/FEATURES.md](docs/FEATURES.md)。

### 支持的数据源

| 平台 | 默认读取位置 | 粒度 | 备注 |
| --- | --- | --- | --- |
| **WorkBuddy** | `~/.workbuddy/projects/**/*.jsonl` + `workbuddy.db` | 调用 / 上下文块 / 积分 / 压缩事件 | 主源；唯一有真实积分口径 |
| **Codex** | `~/.codex/sessions/**/rollout-*.jsonl[.zst]` | 调用 / 工具 / token | 同一会话的多次 resume 按 `session_id` 合并去重 |
| **ZCode** | `~/.zcode/cli/db/db.sqlite`（+ `model-io-*.jsonl` 补充） | 调用 / 工具 / token | 逐调用认 `model_usage`，`turn_usage` 只做交叉校验 |
| **DSH** | `~/.dsh/sessions/**/session.v4.jsonl.zstd` | 调用 / 消息块 / usage | 追加写的多帧 zstd；事件流只到消息粒度 |
| **Antigravity** | `~/.gemini/antigravity/conversations/*.db`（+ `brain/<sid>/` 的 `transcript_full.jsonl`） | 调用 / token / 工具 | protobuf 遥测；新版本把调用写在 transcript，老会话回退 `gen_metadata` |

五个路径都可以用环境变量覆盖（`WORKBUDDY_HOME` / `CODEX_HOME` / `ZCODE_HOME` / `DSH_HOME` / `AG_HOME`），数据全程**只读**。未安装或无会话的平台在首页与统计页置灰不可点；单个源解析失败只跳过该源。更多细节参阅 [docs/DATA.md](docs/DATA.md)。

### 两种模式

| 维度 | 完整模式（推荐） | 静态模式（离线兜底） |
| --- | --- | --- |
| 入口 | `trace_server.py` + 浏览器 | `gen_trace.py` → `trace/index.html` |
| 内容 | 零截断，全部调用与原文 | 最近 150 次调用、每块 3000 字 |
| 前端负担 | 每屏 10–67 KB | 单页 1–4.6 MB |
| 搜索 / 筛选 / JSON API | 有 | 无 |
| 额外要求 | 本地起一个服务 | 无，`file://` 双击即开 |
| 适用 | 日常排查、看全文、脚本取数 | 拷给别人、归档、无 Python 环境查看 |

两种模式共用同一套解析原语，同一份数据算出的数字一致。

### 设计约束

| 硬约束 | 做法 | 效果 |
| --- | --- | --- |
| **0 个 `<script>`** | 服务端渲染完整一屏；展开 / 折叠用原生 `<details>`，翻页与切换全是 `<a href>` | 禁用脚本、托管预览、`file://` 双击都能用；没有水合，没有首屏 JS 解析 |
| **0 个第三方依赖** | 只用 Python 标准库；zstd 走 ctypes 调系统 libzstd，找不到再退命令行 | deb 只声明 `python3 (>= 3.8)` 依赖；运行时不下载包 |
| **0 次构建** | 直接运行仓库里的源码 | 改一行源码，刷新即生效；没有需要升级的运行时依赖 |
| **默认读取不写盘** | 源数据只读，查询和渲染不落缓存；可选 `--cache-db` 仅写独立 SQLite 缓存文件（默认关闭） | 设置隐私规则或密码时保存本机配置 |
| **每请求只返回一屏** | 正文不进列表；翻页、点块、看全文都是一次新请求 | 本机当前库首页 79.3 KB（2026-12-22） |

每次点击都是一次完整请求，热态响应 3–40 ms（[实测](docs/BENCHMARKS.md)）。

### 架构

![Token 轨迹 · 架构图](docs/architecture.svg)

五个源经 `sources/bridge.py` 归一为同一套 `ctx[]` / `calls[]`；`trace_server.py` 一个文件承载数据层、计算层与 HTML / JSON 输出，`gen_trace.py` 提供两种模式共用的解析原语。更多细节参阅 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 命令行

不经过安装包，直接用 Python 运行或生成静态页：

```bash
python3 trace_server.py                       # http://127.0.0.1:8765/
python3 trace_server.py --port 9000 --warm    # 换端口并预解析全部会话
python3 trace_server.py --cache 4             # 内存吃紧时只缓存 4 个会话（会让 /stats 变慢）

python3 gen_trace.py                          # 静态模式：全部会话 → trace/
python3 gen_trace.py path/to/x.jsonl -o out.html
python3 gen_trace.py --all                    # 静态模式保留全部调用（正文仍截 3000 字）
```

`Ctrl+C` 停止服务。`--all` 只取消 150 次调用上限，正文仍受 `MAX_TEXT` 截断，与完整模式不同。端口、访问令牌、缓存、隐私等配置项与 JSON API 速查见 [docs/USAGE.md](docs/USAGE.md)。

## 文档

| 文档 | 内容 |
| --- | --- |
| [docs/USAGE.md](docs/USAGE.md) | 页面导航、启动/探活与 Agent 技能安装、`--port` / `--token` / `--cache` 等参数、JSON API 速查 |
| [docs/FEATURES.md](docs/FEATURES.md) | 全部功能与交互细节 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 四层职责、数据/计算/渲染层实现要点 |
| [docs/DATA.md](docs/DATA.md) | 五个源的字段映射、token 与积分口径、压缩感知算法 |
| [docs/BENCHMARKS.md](docs/BENCHMARKS.md) | 解析耗时、页面体积、渲染帧率实测 |
| [docs/API.md](docs/API.md) | JSON 字段字典、时间戳量纲、取数范式、pandas 示例与 Agent 接入前置 |
| [docs/LIMITS.md](docs/LIMITS.md) | 已知限制与适用边界 |
| [docs/RELEASE.md](docs/RELEASE.md) | deb / bat 产物构成、发版流程、版本历史 |
| [docs/MAINTENANCE.md](docs/MAINTENANCE.md) | 仓库内容、路由声明、自检项 |
| [skills/token-trace/SKILL.md](skills/token-trace/SKILL.md) | Agent 接入技能：先探活再取数、场景到端点速查与口径约束 |

## License

[MITNC-1.0](LICENSE)（MIT + NO CLAUDE）：对所有人保留 MIT 式宽松授权，仅排除 Anthropic 及其关联方；属 source-available，并非 OSI 开源许可证。
