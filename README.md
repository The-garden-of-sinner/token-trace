# Token 轨迹

把本机的 AI 编程会话还原成**逐次调用的 token 轨迹**：每一次调用花了多少积分或多少钱、带上了哪些上下文、缓存命中到哪里，都能逐条回溯到原文。

支持 **WorkBuddy / Codex / ZCode / DeepSeek Harness / Antigravity** 五个数据源，两种模式（浏览器里的完整模式、可拷走的静态页）。**页面零 JavaScript、运行期零写盘、只依赖 Python 3.8+ 标准库** —— 不需要 `pip install`，不需要 node_modules，没有构建步骤。Linux 有 deb 包与桌面图标（银河麒麟 V10 SP1 / 兆芯集显实测），Windows 是单文件 `.bat`。

![会话索引](docs/demo.png)

*会话索引：五个平台的切换、按平台拆分的输入 token 环、近三个月的月历热力图、工作区递归关系与会话列表。截图数据由 `scripts/make_demo.py` 虚构生成，模型 ID 为平台公开标识，不含任何真实用户数据。*

![Python](https://img.shields.io/badge/python-3.8%2B-blue) ![Harness](https://img.shields.io/badge/harness-5%20platforms-6f42c1) ![Frontend](https://img.shields.io/badge/frontend-0%20script-brightgreen) ![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen) ![License](https://img.shields.io/badge/license-MIT-green)

当前版本 **v2.1.6**（未发布；最新 Release 仍是 v2.1.5）。

## 1 概览

### 设计原则：零前端依赖与只读架构

浏览器端只保留 HTML 与 CSS：没有 `<script>`、没有第三方依赖、没有构建步骤，运行期不写盘。这几条是硬约束，下面的实现方式都由它们决定：

| 硬约束 | 做法 | 换来了什么 |
| --- | --- | --- |
| **0 个 `<script>`** | 服务端渲染完整一屏；展开 / 折叠用原生 `<details>`，翻页与切换全是 `<a href>` | 禁用脚本、托管预览、`file://` 双击都能用；没有水合，没有首屏 JS 解析 |
| **0 个第三方依赖** | 只用 Python 标准库；zstd 走 ctypes 调系统 libzstd，找不到再退命令行 | 不用 `pip install`、不用联网装包；deb 只声明 `python3 (>= 3.8)` |
| **0 次构建** | 没有打包器、没有 node_modules、没有产物目录 | 改一行源码，刷新即生效；十年后还能直接跑 |
| **运行期 0 字节写盘** | 源数据只读；启动前设 `sys.dont_write_bytecode`；不落缓存文件、不写日志 | 看一万次调用也不碰 SSD，源数据不会被工具改动 |
| **每请求只返回一屏** | 正文不进列表；翻页、点块、看全文都是一次新请求 | 本机 92 个会话的首页 63.8 KB；同一份数据静态渲染要 1–4.6 MB |

代价是每次点击都要一次完整请求，交互延迟取决于本机往返（热态 3–40 ms，见 [docs/BENCHMARKS.md](docs/BENCHMARKS.md)）。需要无刷新交互的 SPA 不适合；需要能 `curl`、能嵌入只读环境、能离线归档的场景才适用。

### 快速开始

**Linux**（Debian / Ubuntu / 银河麒麟 / 统信 UOS / Deepin，装完有应用菜单项）

```bash
V=2.1.5   # 换成 Release 页上的最新版本号
curl -fLO "https://github.com/The-garden-of-sinner/token-trace/releases/download/v$V/token-trace_${V}_all.deb"
sudo dpkg -i "token-trace_${V}_all.deb"
token-trace
```

> **访问不了 GitHub** 时，给下载 URL 加一个镜像前缀即可，例如
> `https://ghfast.top/https://github.com/.../token-trace_${V}_all.deb`；装好后若想在页面里
> 直接检查 / 下载更新，用 `TRACE_MIRROR=https://ghfast.top token-trace` 启动，检查与下载
> 都走镜像。镜像由第三方提供，只改变下载来源，`SHA256SUMS` 校验照做。

**Windows**（单文件、自包含，不需要管理员权限）

```powershell
Invoke-WebRequest "https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat" -OutFile TokenTrace.bat
.\TokenTrace.bat
```

**源码运行**（任意平台，Python 3.8+）

```bash
python3 trace_server.py        # http://127.0.0.1:8765/，Ctrl+C 退出
```

安装细节、端口、自启、卸载见 [2 安装与发行](#2-安装与发行)。

### 支持的数据源

| 平台 | 默认读取位置 | 粒度 | 备注 |
| --- | --- | --- | --- |
| **WorkBuddy** | `~/.workbuddy/projects/**/*.jsonl` + `workbuddy.db` | 调用 / 上下文块 / 积分 / 压缩事件 | 主源；唯一有真实积分口径 |
| **Codex** | `~/.codex/sessions/**/rollout-*.jsonl[.zst]` | 调用 / 工具 / token | 同一会话的多次 resume 按 `session_id` 合并去重 |
| **ZCode** | `~/.zcode/cli/db/db.sqlite`（+ `model-io-*.jsonl` 补充） | 调用 / 工具 / token | 逐调用认 `model_usage`，`turn_usage` 只做交叉校验 |
| **DSH** | `~/.dsh/sessions/**/session.v4.jsonl.zstd` | 调用 / 消息块 / usage | 追加写的多帧 zstd；事件流只到消息粒度 |
| **Antigravity** | `~/.gemini/antigravity/conversations/*.db`（+ `brain/<sid>/` 的 `transcript_full.jsonl`） | 调用 / token / 工具 | protobuf 遥测；新版本把调用写在 transcript，老会话回退 `gen_metadata` |

五个路径都可以用环境变量覆盖（`WORKBUDDY_HOME` / `CODEX_HOME` / `ZCODE_HOME` / `DSH_HOME` / `AG_HOME`），数据全程**只读**。某个平台没装或没有会话时，首页与统计页的那一项会**置灰不可点**并给出原因，不会点进去看到一页空白；单个源解析失败只跳过该源。逐平台的字段映射与已知坑见 [docs/DATA.md](docs/DATA.md)。

### 架构与主要功能

![Token 轨迹 · 架构图](docs/architecture.svg)

分层职责与「刻意不做」的边界见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

- **逐条取证**：按工作区分组的会话索引；逐轮、逐调用回溯 usage / 积分 / 缓存命中边界 / 带上的块；每个块可看全文、可反查哪些调用带过它
- **压缩感知**：识别上下文压缩，只统计本次请求真正带上的块；压缩事件页把真实账单与修正前后口径并列
- **轮来源与子代理**：每轮标为「用户消息 / 后台任务 / 压缩摘要 / 系统注入 / 内部消息」；子会话优先按 `rootRequestId` 挂到父级
- **检索与聚合**：全库全文搜索、块检索、按工具与 shell 程序的聚合下钻、逐块 / 逐调用排行
- **概览图表**：平台输入 token 环、近三个月月历热力图、上下文五类构成与净变化、块面积地图
- **取数**：18 个 JSON 端点，统一 `{ok, data, meta}`；跨会话宽表含 `credit` / `cost` / `is_sub`

完整清单见 [docs/FEATURES.md](docs/FEATURES.md)。

### 两种模式

| 维度 | 完整模式（推荐） | 静态模式（离线兜底） |
| --- | --- | --- |
| 入口 | `trace_server.py` + 浏览器 | `gen_trace.py` → `trace/index.html` |
| 内容 | 零截断，全部调用与原文 | 最近 150 次调用、每块 3000 字 |
| 前端负担 | 每屏 10–67 KB | 单页 1–4.6 MB |
| 搜索 / 筛选 / JSON API | 有 | 无 |
| 额外要求 | 本地起一个服务 | 无，`file://` 双击即开 |
| 适用 | 日常排查、看全文、脚本取数 | 拷给别人、归档、无 Python 环境查看 |

完整模式每次只返回一屏：翻页、打开某次调用、读取某个块的全文，都是一次新的后端请求，由服务端查数据、算缓存边界、渲染 HTML。页面不预加载其他视图，其余内容通过链接逐层进入。

零 JavaScript 也有现实原因：托管预览（`/static-html/<hash>/`）不执行 `<script>`，所以核心路径只能用 `<a href>` 与原生 `<details>`，禁用脚本照样能用。两种模式共用同一套解析原语，数字只有一个来源。

## 2 安装与发行

### 一键安装（推荐）

从 [Releases 最新页](https://github.com/The-garden-of-sinner/token-trace/releases/latest)
下载附件即可，**不用 clone 仓库、不用 pip install、不用构建**。

**Linux（Debian / Ubuntu / 银河麒麟 / 统信 UOS / Deepin）**

```bash
V=2.1.5   # 换成 Release 页上的最新版本号
curl -fLO "https://github.com/The-garden-of-sinner/token-trace/releases/download/v$V/token-trace_${V}_all.deb"
sudo dpkg -i "token-trace_${V}_all.deb"
token-trace                     # 起服务并自动打开浏览器
```

装好后也可以从应用菜单点「Token 轨迹」。只依赖系统自带的 `python3 (>= 3.8)`，
`dpkg` 不会联网拉第三方包；`token-trace stop` 停止、`token-trace status` 查状态、
`TRACE_PORT=9000 token-trace` 换端口。

**Windows**

下载 `TokenTrace.bat` 双击即可；单文件自包含，不需要同目录放任何 `.py`，
也不需要管理员权限。或者一行命令下载并启动：

```powershell
Invoke-WebRequest "https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat" -OutFile TokenTrace.bat
.\TokenTrace.bat
.\TokenTrace.bat shortcut       # 首次：创建带图标的桌面 / 开始菜单快捷方式
```

Release 还附 `SHA256SUMS`。`.bat` 是纯文本，Windows 不支持对它做 Authenticode 签名，
所以完整性靠哈希清单核对：

```bash
sha256sum -c SHA256SUMS
```
```powershell
Get-FileHash .\TokenTrace.bat -Algorithm SHA256   # 与 SHA256SUMS 里的值比对
```

下面几节讲从源码运行与产物细节，只想用工具的话到这里就够了。

### 前置条件

| 组件 | 说明 |
| --- | --- |
| Python 3.8+ | 仅标准库；实测 3.8 与 3.13 均可 |
| WorkBuddy 会话数据 | `~/.workbuddy/projects/**/*.jsonl` 与 `~/.workbuddy/workbuddy.db`，由客户端产生，本工具只读 |
| 浏览器 | 任意；纯 HTML 页面，零脚本、无构建步骤 |
| Windows：PowerShell 5.1+ | 系统自带，仅启动器用到；核心 Python 文件不依赖它 |

全部依赖仅 Python 标准库与只读的会话文件；安装到用户目录即可，
服务运行期保持对 WorkBuddy 数据零写入。

### Linux：一键启动

```bash
./start.sh                     # 后台起服务 → 等就绪 → 开浏览器
./start.sh stop                # 停止
TRACE_PORT=9000 ./start.sh     # 换端口
TRACE_NO_BROWSER=1 ./start.sh  # 只起服务、不开浏览器（无头 / 自动化）
```

双击桌面图标效果相同。克隆到新机器时先跑一次 `./install-desktop.sh`：它把
`token-trace.desktop` 模板里的 `@EXEC@` 替换成当前目录的 `start.sh` 绝对路径，
再装到桌面与 `~/.local/share/applications/`，不写死任何用户名或目录。

`start.sh` 用系统 `python3 -B`（`-B` 保持零写盘），实测冷启动 2.0 s、未预热常驻 23.5 MB；
停止走 `POST /shutdown` 让服务自己退出，不依赖 `pkill` 找 PID。

### Windows：一键启动

```powershell
.\windows\start.cmd                    # 双击或命令行，一键启动
.\windows\start.ps1 stop               # 停止
.\windows\start.ps1 restart            # 重启
.\windows\start.ps1 status             # 查看状态
.\windows\start.ps1 -Port 9000         # 换端口
.\windows\install-shortcut.ps1         # 首次：创建桌面 / 开始菜单快捷方式
```

数据目录默认 `%USERPROFILE%\.workbuddy`；客户端装在别处时用 `-WorkBuddyHome`
或环境变量 `WORKBUDDY_HOME` 覆盖。

### 命令行

```bash
python3 trace_server.py                       # http://127.0.0.1:8765/
python3 trace_server.py --port 9000 --warm    # 换端口并预解析全部会话
python3 trace_server.py --cache 4             # 内存吃紧时只缓存 4 个会话（会让 /stats 变慢）

python3 gen_trace.py                          # 静态模式：全部会话 → trace/
python3 gen_trace.py path/to/x.jsonl -o out.html
python3 gen_trace.py --all                    # 静态模式保留全部调用（正文仍截 3000 字）
```

`Ctrl+C` 停止服务。`--all` 只取消「最多 150 次调用」的裁剪，正文截断由静态模式自身的
`MAX_TEXT` 控制，所以它不等于完整模式。

## 3 文档

| 文档 | 内容 |
| --- | --- |
| [docs/USAGE.md](docs/USAGE.md) | 页面导航、`--port` / `--token` / `--cache` 等参数、JSON API 速查 |
| [docs/FEATURES.md](docs/FEATURES.md) | 全部功能与交互细节 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 四层职责、数据/计算/渲染层实现要点 |
| [docs/DATA.md](docs/DATA.md) | 五个源的字段映射、token 与积分口径、压缩感知算法 |
| [docs/BENCHMARKS.md](docs/BENCHMARKS.md) | 解析耗时、页面体积、渲染帧率实测 |
| [docs/API.md](docs/API.md) | JSON 字段字典、时间戳量纲、pandas 示例 |
| [docs/LIMITS.md](docs/LIMITS.md) | 已知限制与适用边界 |
| [docs/RELEASE.md](docs/RELEASE.md) | deb / bat 产物构成、发版流程、版本历史 |
| [docs/MAINTENANCE.md](docs/MAINTENANCE.md) | 仓库内容、路由声明、自检项 |

## License

MIT
