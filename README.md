# Token 轨迹

把本机的 AI 编程会话还原成**逐次调用的 token 轨迹**：每一次调用花了多少积分或多少钱、带上了哪些上下文、缓存命中到哪里，都能逐条回溯到原文。

支持 **WorkBuddy / Codex / ZCode / DeepSeek Harness / Antigravity** 五个数据源，两种模式（浏览器里的完整模式、可拷走的静态页）。**页面零 JavaScript、运行期零写盘、只依赖 Python 3.8+ 标准库** —— 不需要 `pip install`，不需要 node_modules，没有构建步骤。Linux 有 deb 包与桌面图标（银河麒麟 V10 SP1 / 兆芯集显实测），Windows 是单文件 `.bat`。

![会话索引](docs/demo.png)

*会话索引：五个平台的切换、按平台拆分的输入 token 环、近三个月的月历热力图、工作区递归关系与会话列表。截图数据由 `scripts/make_demo.py` 虚构生成，模型 ID 为平台公开标识，不含任何真实用户数据。*

![Python](https://img.shields.io/badge/python-3.8%2B-blue) ![Harness](https://img.shields.io/badge/harness-5%20platforms-6f42c1) ![Frontend](https://img.shields.io/badge/frontend-0%20script-brightgreen) ![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen) ![License](https://img.shields.io/badge/license-MIT-green)

## 目录

[1 概览](#1-概览) · [2 安装与发行](#2-安装与发行) · [3 使用指南](#3-使用指南) · [4 功能详解](#4-功能详解) · [5 实现与维护](#5-实现与维护) · [6 实测与口径](#6-实测与口径) · [7 已知限制](#7-已知限制)

---

## 1 概览

### 设计原则：零前端依赖与只读架构

不是「顺手没用框架」，而是把浏览器端能做的事压到只剩 HTML 与 CSS。这条约束决定了后面所有的实现方式：

| 硬约束 | 做法 | 换来了什么 |
| --- | --- | --- |
| **0 个 `<script>`** | 服务端渲染完整一屏；展开 / 折叠用原生 `<details>`，翻页与切换全是 `<a href>` | 禁用脚本、托管预览、`file://` 双击都能用；没有水合，没有首屏 JS 解析 |
| **0 个第三方依赖** | 只用 Python 标准库；zstd 走 ctypes 调系统 libzstd，找不到再退命令行 | 不用 `pip install`、不用联网装包；deb 只声明 `python3 (>= 3.8)` |
| **0 次构建** | 没有打包器、没有 node_modules、没有产物目录 | 改一行源码，刷新即生效；十年后还能直接跑 |
| **运行期 0 字节写盘** | 源数据只读；启动前设 `sys.dont_write_bytecode`；不落缓存文件、不写日志 | 看一万次调用也不碰 SSD，源数据不会被工具改动 |
| **每请求只返回一屏** | 正文不进列表；翻页、点块、看全文都是一次新请求 | 本机 92 个会话的首页 63.8 KB；同一份数据静态渲染要 1–4.6 MB |

代价也说清楚：每次点击都是一次完整请求，交互依赖本机往返 —— 这是拿「热态 3–40 ms」换来的（见 [6 实测与口径](#6-实测与口径)）。**如果你要 SPA 式体验，这个项目不适合；如果你要一个能 `curl`、能嵌进只读环境、能离线归档的取证工具，它就是照这个目标做的。**

### 快速开始

**Linux**（Debian / Ubuntu / 银河麒麟 / 统信 UOS / Deepin，装完有应用菜单项）

```bash
V=2.1.4   # 换成 Release 页上的最新版本号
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

五个路径都可以用环境变量覆盖（`WORKBUDDY_HOME` / `CODEX_HOME` / `ZCODE_HOME` / `DSH_HOME` / `AG_HOME`），数据全程**只读**。某个平台没装或没有会话时，首页与统计页的那一项会**置灰不可点**并给出原因，不会点进去看到一页空白；单个源解析失败只跳过该源。逐平台的字段映射与已知坑见 [数据来源与口径](#数据来源与口径)。

### 架构一览

![Token 轨迹 · 架构图](docs/architecture.svg)

> 图源是 `docs/architecture.mmd`，README 引用 `docs/architecture.svg`，不依赖阅读器是否支持 Mermaid；浅色 / 深色主题都可读。

| 层 | 职责 | 刻意不做 |
| --- | --- | --- |
| 数据源 | `sources/` 下每平台一个模块：WorkBuddy（`projects/**/*.jsonl` + `workbuddy.db`）、Codex（`~/.codex/sessions/**/rollout-*.jsonl[.zst]`）、ZCode（`~/.zcode/cli/db/db.sqlite` + model-io 补充源）、DeepSeek Harness（`~/.dsh/sessions/**/session.v4.jsonl.zstd` 事件流）、Antigravity（`~/.gemini/antigravity/conversations/*.db` 的 protobuf 遥测），全部只读；`bridge.py` 把五个源归一成同一套 `ctx[]` / `calls[]` | 不写回、不复制一份数据、不建中间库 |
| 数据层 | `build(path, full=True)` 重建块序列；`Store` 按会话数自适应常驻 + 前缀和派生索引 | 不建倒排索引、不落盘 |
| 计算层 | `call_state` / `call_outline` / `block_users` / `search` / `trend_rows` 等，O(1) 或二分 | 不把整段上下文展开到页面 |
| 渲染 / API 层 | 每请求只产出一屏 HTML 或一条 `{ok, data, meta}` JSON；CSS 按页注入 | 不一次性注入大 JSON、不截断全文 |

外部源统一走 `sources/bridge.py`：会话 id 带平台前缀（`codex-` / `zcode-` / `dsh-` / `antigravity-`），伪路径 `<src>://<sid>` 在 `build()` 入口分发，下游的统计、检索、路由不需要知道原始数据是 JSONL、SQLite、zstd 事件流还是 protobuf。

### 两种模式

| 维度 | 完整模式（推荐） | 静态模式（离线兜底） |
| --- | --- | --- |
| 入口 | `trace_server.py` + 浏览器 | `gen_trace.py` → `trace/index.html` |
| 内容 | 零截断，全部调用与原文 | 最近 150 次调用、每块 3000 字 |
| 前端负担 | 每屏 10–67 KB | 单页 1–4.6 MB |
| 搜索 / 筛选 / JSON API | 有 | 无 |
| 额外要求 | 本地起一个服务 | 无，`file://` 双击即开 |
| 适用 | 日常排查、看全文、脚本取数 | 拷给别人、归档、无 Python 环境查看 |

完整模式解决的是一对矛盾：**内容要全，页面又不能重**。做法是把「展开」变成一次后端请求 —— 翻页、点某次调用、看某个块的全文，都由服务端查数据、算缓存边界、渲染好一屏再返回。浏览器永远只拿一屏，但任何一条数据都能顺着链接走到，一个字符都不丢。

零 JavaScript 是踩出来的硬约束：托管预览（`/static-html/<hash>/`）不执行 `<script>`，所以核心路径全部是 `<a href>` + 原生 `<details>`，禁用脚本照样能用。两者共用同一套解析原语，不会算出两套数字。

### 功能总览

**逐条取证**

- 按工作区分组的会话索引，可按时间 / 积分 / 调用数排序；逐轮、逐调用回溯 usage、积分、缓存命中边界与带上的块
- 每个块单独看全文，超长块自动分片；可反查「哪些调用带过它」；思考过程与最终回答按段分片（不占输入上下文）
- **压缩感知**：识别上下文压缩，只统计本次请求真正带上的块；压缩事件页把真实账单与修正前后口径并列，可人工核对
- **轮来源标签**：`role=user` 不都是你输入的。每轮标为「用户消息 / 后台任务 / 压缩摘要 / 系统注入 / 内部消息」，非真人输入显示可读摘要，可按类别筛选
- **子代理隶属树**：优先用子会话的 `rootRequestId` 精确对照派发它的 `Agent` 调用，字段缺失才退回 5 秒时间窗；子会话也可作为父级

**检索与聚合**

- 全库全文搜索，命中片段带跳转；按命中 / 未命中 / 跨边界筛选
- **块检索**：按块聚合列出全部命中，给出块内命中总数与所在分片，点片号直跳并高亮
- **工具与命令聚合**：按工具看调用次数 / 积分 / 命中率，按 shell 程序看执行频次，可下钻到该工具的每一次调用
- **筛选与排序**：逐块 / 逐调用排行（token / 次数 / 乘积），种类与日期三维组合，排序键与正序 / 倒序都可切，筛选状态在翻页时保持

**概览与图表**

- **首页全库画像**：「全部」视图是按平台拼接的输入 token 环（图例按 token 降序、与单平台按模型环一致；弧宽对极小占比做可见性保底、图例给真实占比）+ 近三个自然月并排的**月历热力图**（每月 7 列 × 6 行方块，竖向周一→周日；格子涂当天全平台合计、颜色连续，气泡里再按平台拆开；月初补位与本月未到的日子直接留白，只有「有格子但无记录」才留实底）；切到单个平台回到按模型环 + 同一套月历（改用该平台颜色）
- **首屏启动层**：首页一片全屏留白上居中放「会话解析中」+ 当前视图真实的会话数 / 调用数，配一枚**灰边彩循环** logo（静态灰环 + `conic-gradient` 经 `mask` 挖空的彩环只做 `rotate`）。纯 CSS、零 JS：长帧期间浏览器本来就不提交新帧，动画按文档时间线走到点后的第一次绘制恰是长帧结束后的那一帧，于是「加载完成自动切主页」由绘制节奏天然完成，不需要 `load` 事件。所有动效只用 `transform` / `opacity`（合成线程驱动，主线程被布局占住时 logo 仍在转，不会「顿一下」把卡顿暴露出来）；基础态隐藏 + `prefers-reduced-motion` / 打印整层 `display:none` 双保险。检查更新回跳首页带 `_upd=1` 时跳过该层，不把「会话解析中」误当成检查过程的加载态。详见「渲染性能」节
- **上下文趋势**：五类内容的累计组成与净变化（25% 网格、左侧刻度、命中率折线、压缩 / 冷启动旗标），按调用 / 按轮切换
- **上下文块地图**：面积 ∝ 字数的 SVG treemap，按类型着色、同色深浅二次编码，点任意块直跳全文
- **活动日历**：GitHub 式 7 × 26 周贡献图，按每次调用的真实发生日分色

**体验与接入**

- **轻量视觉系统**：低饱和墨青主色 + 近墨灰链接、CSS 设计令牌 + 深浅色、构成环、归档 / 退役斜纹条、KPI 连续数字带（列宽按内容分配），图表样式按页面按需注入
- **纯 CSS 动效**：跨文档淡入、KPI 局部 morph、分区入场错峰、环图逐段生长、折线从左往右描出、`<details>` 高度渐变；`prefers-reduced-motion` 与打印一律关闭
- 统一检索入口（按字符 / 按块由服务端分流）、单行工具条、悬浮「返回上一层」与页脚同名链接
- **同机互链**：探测到 WorkBuddy 用量监视在跑，才在工具条与页脚放「实时用量 ↗」；没跑就不渲染，页面上不留死链
- **翻页与排序**：多于一页时分页条才出现，含首页 / 尾页、当前页左右页码窗口（页数多时省略号收拢）与跳页输入框，长列表不必一页页点；单页列表不渲染禁用按钮（会话页最多挂五个分页条，全部隐藏）。首页会话列表的「最近修改 / 积分 / 调用数」与排行页的「token / 次数 / 乘积」都点击当前项即可切换正序 / 倒序，排序状态在翻页、平台切换、切换对象与筛选间保持。排行页正序时会把用量为 0 的对象（usage 缺失的调用、空块）压到末尾，避免开头几十页全是 0
- **空闲退出与手动停止**：默认 10 小时无页面访问自动停服，释放会话缓存内存；页脚「停止服务」经确认浮窗 + 同源 POST 立即退出。两者都不写盘、不自动拉起，需要时重新从应用菜单或终端启动
- **成本洞察**：`/stats` 除总额外给出「缓存读 / 未命中 / 输出」三段占比（`/api/stats` 的 `cost_fresh` / `cost_cache` / `cost_out`）——命中率 96% 时缓存读仍可能是主要开销；再按工具归因未命中 token（折叠成一行，摘要直接给最大来源占比，实测 Bash 占一半），指出「谁在往上下文里灌东西」；会话页在用过多个模型时一行提示「切换过 N 个模型，换模型重建缓存」并给出当前命中率
- **版本与更新提示**：页眉最右上角（面包屑行右侧）放一枚胶囊，内用细竖线分隔「自动检查更新」开关与版本区（当前版本 + 可点的「检查更新」）；与标题行的平台切换分开。**新安装默认关闭**，手动开启后本次进程才查；关闭态点一下弹确认层，写明约几 KB 流量、不上传任何本地数据，确认后才开启（纯 CSS `:target`，零脚本）。`检查更新` 在本页走 `/check` 做版本比对（最长 5 秒），查完 303 回原页并弹出结果浮窗：「已是最新版本」/「有可用更新 vX」/ 失败原因 / 已禁用；有新版本时按钮本身也变成「有可用更新 vX」，浮窗里给 Release 入口。顶部另有一条常驻提示直达对应 Release。浮窗里的「下载到本地」会把资产下到 `~/Downloads/token-trace-updates/` 并校验 SHA256，但**不自动安装**（装包要 root，见「已知限制」13），`--no-update-check` 可强制禁用
- 18 个 JSON 端点，统一 `{ok, data, meta}` 信封；跨会话分析宽表与字段字典见 [docs/API.md](docs/API.md)
- Linux / Windows 各有一键启动与停止脚本，幂等、自动开浏览器


## 2 安装与发行

### 一键安装（推荐）

从 [Releases 最新页](https://github.com/The-garden-of-sinner/token-trace/releases/latest)
下载附件即可，**不用 clone 仓库、不用 pip install、不用构建**。

**Linux（Debian / Ubuntu / 银河麒麟 / 统信 UOS / Deepin）**

```bash
V=2.1.4   # 换成 Release 页上的最新版本号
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

### 发行产物

Release 里附两个开箱即用的包和一份校验清单，**都不需要 clone 仓库**：
下载入口见「一键安装（推荐）」。

| 产物 | 平台 | 用法 |
| --- | --- | --- |
| `token-trace_<版本>_all.deb` | Debian / Ubuntu / 麒麟等 | `sudo dpkg -i ...`，应用菜单或终端 `token-trace` |
| `TokenTrace.bat` | Windows | 双击，单文件自包含；`shortcut` 建带图标的快捷方式 |
| `SHA256SUMS` | 全平台 | `sha256sum -c SHA256SUMS` 核对附件完整性 |

#### Linux：deb 包

```bash
sudo dpkg -i token-trace_<版本>_all.deb
token-trace                  # 起服务 + 开浏览器
token-trace stop             # 停止
token-trace status           # 查看状态
TRACE_PORT=9000 token-trace  # 换端口
```

装到 `/usr/share/token-trace/`（3 个顶层 `.py` + `sources/`、`core/` 两个包 + `docs/` + README + LICENSE）、`/usr/bin/token-trace`
和 `/usr/share/applications/token-trace.desktop`。依赖只有 `python3 (>= 3.8)` ——
探活与关停都走 Python 标准库，不依赖 `curl`；没有 `xdg-open` 时只打印 URL，不会失败。
只读 `~/.workbuddy`，不写系统数据目录。

#### Windows：单文件 bat

`TokenTrace.bat` 是**自包含**的：12 个运行期模块（3 个顶层 `.py` + `core/` 2 个 +
`sources/` 7 个）与 `assets/TokenTrace.ico` 经 zlib + base64 压缩后内嵌在文件尾部。双击时脚本自动寻找
Python 3.8+（`py -3` → PATH → 常见安装目录 → WorkBuddy 内置运行时），把一段纯 ASCII
loader 释放到 `%LOCALAPPDATA%\TokenTrace\launcher.py`，由它在内存里注册 `gen_trace`
并启动服务，等就绪后打开浏览器。

- **不需要** clone 仓库、同目录放 `.py`、`pip install` 或管理员权限；
- 正常启动只写 `launcher.py`（纯 ASCII），两个真实源码始终在内存里，避开中文 Windows
  控制台的编码问题；图标只在 `shortcut` 子命令时释放为同目录 `TokenTrace.ico`。
  bat 本身纯 ASCII + CRLF、无 BOM，不写死任何路径；
- 重复双击只开浏览器，不会多起进程；启动横幅带版本号；
- 子命令：`stop` / `status` / `shortcut`（建带图标的桌面与开始菜单快捷方式）/
  `version` / `help`；`TRACE_PORT=9000` 换端口，
  `TRACE_PYTHON=C:\path\to\python.exe` 指定解释器；
- 图标源是 `scripts/make_icon.py`（Pillow 生成 16–256 七档 ico），
  Linux 侧同一份设计装进 hicolor 主题；`windows/install-shortcut.ps1` 也优先用它；
- **bat 不能内嵌图标或做 Authenticode 签名**：批处理是纯文本，不是 PE 文件
  （Windows 的图标与签名都针对 PE）。图标通过快捷方式实现，完整性由 Release 的
  `SHA256SUMS` 保证；`windows/sign-release.ps1` 是给维护者用自有证书签 `.ps1`
  的可选入口，仓库不附带任何证书。详见「已知限制」；
- **Windows 真机只在 2026-11-07 试过一轮，覆盖面仍有限**，见「已知限制」第 8 条。

#### 从源码重建

```bash
python3 scripts/make_icon.py         # -> assets/TokenTrace.ico / token-trace.png
python3 scripts/build_win_bat.py     # -> dist/TokenTrace.bat（自动内嵌图标）
./scripts/build_deb.sh               # -> dist/token-trace_<VERSION>_all.deb（需 dpkg-deb）
python3 scripts/build_deb.py         # 无 dpkg-deb 时（如 Windows）的等价构建，纯标准库
python3 scripts/make_checksums.py    # -> dist/SHA256SUMS
./scripts/release.sh                 # tag 已推到远端后，建 Release 并上传三者
```

版本号统一放在 `scripts/VERSION`；`dist/` 与 `.build/` 不入库。
`build_deb.py` 直接读取 `build_deb.sh` 的 heredoc 作为唯一内容来源，再用标准库写出
ar + `control.tar.gz` + `data.tar.gz` 容器，因此与 `dpkg-deb` 产物同构、不会两处维护漂移；
它只用于「本机没有 `dpkg-deb`」的场景，Linux 发版仍以 `build_deb.sh` 为准。
tar 成员与 gzip 容器头的 `mtime` 都固定为 0（`GzipFile(..., mtime=0)`），同输入两次
构建字节一致，可用 `sha256sum` 复核。校验：`dpkg-deb -c dist/token-trace_<VERSION>_all.deb`。


### 版本与更新

当前版本 **v2.1.5**（正式版；版本号写在 `scripts/VERSION`，去掉 `-exp` 后 GitHub Release 会进入 `/releases/latest`）：

- **v2.1.5（2026-11-29）远程部署修复与文档对齐**：`--host 0.0.0.0 --token` 下 `/shutdown` 与 `/download` 原先因同源校验把 Host 钉死 loopback 而恒 403（与 `main()` 允许的远程启动形态互斥），现改为 Host 非 loopback 时以合法令牌为准：跨站 Origin 仍拒、无令牌仍拒，DNS rebinding 不受影响；`--no-update-check` 的 help 与“默认不查”对齐。README 修六处漂移：宽表 16 → **18 列**、`PAGE_SESSIONS` 40 → **32**、deb “两个 `.py`” → 3 个顶层 py + `sources/` + `core/`、bat “两个文件” → 12 个运行期模块、四源 → **五源**并补 `AG_HOME`、`src=` 补 `antigravity`、Windows 真机验证陈述统一；配置表补 `--idle-timeout` / `--no-update-check`；`docs/architecture.mmd` / `.svg` 补 Antigravity 数据源。自检 302 → **310 项**（新增文档一致性与同源校验用例）
- **v2.1.4（2026-11-28）DSH 工具字段修复**：真实 DSH 的工具参数在 `data.arguments`、工具返回在 `data.message.content[].text`，旧代码只读 `data.input` / `data.content`，导致 563 个工具参数块与 563 个工具返回块全部是空 `{}`；`callId` 藏在 `message.toolCallId` / `message.source.callId`，旧代码读不到只能退到 `last_tool` 猜工具名。三处改为真实字段优先、旧简化写法兼容；调用切分与轮次口径不变。自检 **302 项全过**
- **v2.1.3（2026-11-27）Antigravity 新版数据源**：适配 v2.35.1 起把调用写到 `brain/<sid>/transcript_full.jsonl` 的变化，恢复 11/26–27 的调用与热力图；修复 `gen_metadata.idx` 被误当 step 索引导致整段会话挤到同一天的问题；transcript 完整覆盖时优先使用，老会话回退 gen，空模型名按调用序号补齐；缓存键纳入 WAL 与 transcript 签名。自检 **300 项全过**
- **v2.1.3 价目表补齐**：新增 Gemini 4 Neon、Claude Sonnet 5.5（含点号别名）、hy4-flash；hy4-flash 原先被 hy4 前缀匹配成 12 倍价，已修正；无独立公开价的 Antigravity 路由后缀标 `approx`
- **v2.1.2（2026-11-23）**：三张演示配图按当前界面重拍（首页月历、会话概览、成本三段拆分与工具未命中归因的全局统计），价目表补入 GPT-6.2 / Gemini 3.8 Flash / Kimi K3.1 Pro / Hy3 等新模型并标清引导价与无官方按量价的口径；修 Windows 自检的安装指引断言与单文件 `status` 子命令的超时参数。自检 **295 项全过**
- **页眉与更新交互**：版本区顺序改为「当前版本 → 检查更新」，去掉外链箭头；检查结果不再单独出页，改为原页 `:target` 浮窗（有可用更新 / 已是最新 / 失败 / 已禁用四态），有新版本时按钮显示「有可用更新 vX」；检查回跳跳过首页「会话解析中」启动层；更新胶囊上下收紧；首页平台环图例按输入 token 降序，与单平台按模型环对齐。自检 **265 项全过**
- **DSH 适配器修复**：按 `session-<id>` 父目录定位会话，点开单个会话不再解压全库；助手回复写入调用 `out`，输出全文与 `scope=outputs` 搜索可用；`tool/result` 块标签带工具名；日期统一走 `core.text.day_key()`；子代理补 `root` / `agent_reqs`，首页可自动折叠挂载；`_PARSED` 缓存加 4096 上限清理
- **版本比较修正**：`_ver_key()` 固定补齐四位主版本并加正式版权重位，预发布版现在能识别同名正式版更新；版本号收敛为标准三段式 `2.1.0`
- **平台筛选文案**：`/search?src=` 概览改用友好平台名（如 `Codex`、`DeepSeek Harness`），会话数仍按该平台实际参与扫描的结果计
- **deb 打包修正**：`build_deb.sh` 补打 `core/` 包，修复安装后启动即 `ModuleNotFoundError: core` 的问题
- **演示与自检收尾**：合成数据补齐模型名写法变体、压缩点 token 骤降与跨自然日会话；越界检索词改为从样例正文动态提取；演示模式隔离全部外部源数据目录，避免真实会话混入
- **时间戳口径统一**：`core.text._ms` 支持 ISO8601 字符串（Codex rollout 用），`sources/codex.py` 删除局部实现改为复用公共函数
- **接口文档补全**：`docs/API.md` 补齐 `src` / `cost` 字段与 `?src=` 参数说明，字段数由 16 更正为 18

v1.4.0 及更早的变更（Antigravity 接入、月历热力图、环图闭合弦修复、DSH 与跨平台解压等）见 Releases。

每个版本的完整变更（修复细节、自检项数、产物校验值）都在 GitHub Releases，按 tag 倒序排列：

**→ [github.com/The-garden-of-sinner/token-trace/releases](https://github.com/The-garden-of-sinner/token-trace/releases)**

**页内更新入口**：页眉最右上角（面包屑行右侧）是「自动检查更新」开关与版本区（当前版本 +「检查更新」），
与标题行右侧的平台切换分在两行，不再挤在一起。**新安装默认关闭**，手动开启后本次进程才查；开关开启时
点一下即关，关闭时点一下弹确认层，写明「约几 KB 流量、不上传任何本地数据」，确认后才开启
（纯 CSS `:target` 显隐，取消链接 `href="#"` 即收起，全程零脚本）。点击「检查更新」在本页
主动比对版本，查完 303 回原页弹结果浮窗；有新版本时按钮变成「有可用更新 vX」，浮窗里给 Releases 入口。
当前版本同时显示在页眉胶囊里，页脚写的是 `token-trace vX`，后面跟 © 署名「大晋帝国之谶」与知乎 / GitHub 两个主页链接。
开启后查到新版（5 秒超时）就在页面顶部出一条窄提示，直达对应 Release 页。零写盘，不记住上次
选择，每次启动都回到默认关闭。

- **可选下载并校验，但不自动安装**：浮窗里的「下载到本地」会把对应 `.deb` / `.bat` 与 `SHA256SUMS`
  下到 `~/Downloads/token-trace-updates/`，逐字节比对 SHA256 后才落盘，然后只给出安装命令
  （Linux `sudo dpkg -i …`，Windows 关闭服务后替换 `.bat`）。不执行 root 安装、不覆盖运行中的文件，
  避免把更新做成一条远程代码执行路径。下载目录可用 `TRACE_DOWNLOAD_DIR` 改。
- **访问不了 GitHub 时可用镜像**：启动时设 `TRACE_MIRROR=https://ghfast.top`（或任意兼容
  `前缀/https://github.com/...` 的加速服务），检查与下载都会走该前缀；浮窗失败提示里也会给出这条命令。
  镜像由第三方提供，只影响下载来源，SHA256 校验仍然照做。
- **唯一的自动外联**：启动/手动检查只请求 `api.github.com` 的 `releases/latest`，不带任何本地数据，结果只写内存
  （不落盘、不缓存到磁盘、不参与页面渲染）。只有用户点「下载到本地」才会额外请求 GitHub 资产与 `SHA256SUMS`。
  失败静默，页面上不出现任何错误提示。
- **可整条关掉**：`--no-update-check` 或环境变量 `TRACE_NO_UPDATE_CHECK=1`。
- **版本号只有一个来源**：`scripts/VERSION`。deb 把它装到 `/usr/share/token-trace/VERSION`，
  单文件 bat 用 `set TRACE_VERSION=%VER%` 传入，源码运行直接读仓库里的那份；都没有时回落
  `dev`，开发快照不参与新旧比较（既不提示更新，也不会被当成「比线上新」）。

发版流程见上一节「从源码重建」。


## 3 使用指南

### 页面导航

打开首页后按「工作区 → 会话 → 轮 / 调用 → 上下文块 → 块全文」逐层进入。
每一级都是独立 URL，可收藏、分享、用 `curl` 直接取。

![会话概览](docs/demo-session.png)

*会话概览：12 项统计、模型切换与历史压缩提示、上下文文本构成环、可见规模与归档 / 退役对比条，以及按轮 / 按调用 / 工具 / 趋势的入口卡。同一份虚构数据。*

| 路由 | 内容 |
| --- | --- |
| `/` | 会话索引；`?sort=mtime\|credit\|calls`、`?ws=`、`?src=`、`?refresh=1` |
| `/stats` | 跨会话聚合、最贵 20 次调用、最大 20 个块、**成本最高的 20 个块**（≈ 估算 token × 被携带次数）、冷启动断点；`?src=` 只看单个平台 |
| `/rank?what=&sort=&order=&k=&cx=&from=&to=&p=&cal=&calfield=` | **筛选与排序**：逐块 / 逐调用排行，每一行就是一个上下文块或一次调用本身，不做会话 / 日期聚合；`what=block\|call`，块按 `sort=token\|count\|product`（块 token / 被携带次数 / 乘积），调用按 `sort=token\|in\|out`（合计 / 输入 / 输出）；`order=asc` 切正序（缺省即降序，非法值回落降序），正序时用量为 0 的对象排在末尾；`k=` 按种类（块类型 / 模型）筛选，**支持逗号分隔多选**（如 `k=tool_result,user`，下拉里逐项点选 / 取消，是并集不是交集）；`from=`/`to=` 按本地日期闭区间筛选，可任意组合。`what=block` 时默认排除「压缩摘要」块，`cx=1` 才纳入。`cal=YYYY-MM` / `calfield=from\|to` 只控制自绘日历显示哪个月、哪个弹层保持展开，**不参与筛选** |
| `/search?q=&scope=&mode=&src=` | 全文搜索；`scope=blocks\|outputs\|turns\|all`；`mode=blocks` 由服务端转交按块检索；会话内为 `/s/<sid>/search` |
| `/find?q=&p=` | **按块精确检索**（跨会话）；`/s/<sid>/find?q=` 为会话内；也可从搜索框切「按块匹配」进入 |
| `/tools?tool=&view=&q=&p=&src=` | **工具与命令聚合**；`view=tools\|progs` 切换，`tool=` 下钻到该工具全部调用；会话内为 `/s/<sid>/tools` |
| `/s/<sid>/trend?g=&mode=&p=` | **上下文趋势**；`g=call\|turn` 粒度，`mode=total\|delta` 累计组成 / 净变化 |
| `/s/<sid>/map?k=&n=` | **上下文块地图**；`k=` 按块类型聚焦（`user` / `injected` / `tool_result` / `tool_call` / `assistant`），`n=4..48` 控制铺砖数，默认 24 |
| `/s/<sid>/compact` | **压缩事件校验**：真实账单与修正前 / 后统计逐条并列 |
| `/s/<sid>?view=turns\|calls&p=&kind=` | 会话概览，按轮或按调用分页；按轮时 `kind=all\|user\|task\|compact\|injected\|other` 按来源筛选 |
| `/s/<sid>/t/<n>?p=` | 单轮的全部调用，每页 40 条（一轮几百次调用也不会撑破单页上限） |
| `/s/<sid>/c/<seq>?state=&p=` | 单次调用的上下文块清单；`state=all\|hit\|miss\|part` |
| `/s/<sid>/b/<idx>?part=&q=&ref=` | 块全文分片；`raw=1` 纯文本，`q=` 高亮命中并列出命中片 |
| `/s/<sid>/o/<seq>?seg=&part=` | 该次调用的输出（思考 / 回答）分片 |
| `/api` | API 文档页 |

![全局统计](docs/demo-stats.png)

*全局统计：成本三段拆分（缓存 / 未命中 / 输出）、按工具的未命中 token 归因、会话热力图与最贵调用排行；同一套平台切换，`?src=dsh` 时只算 DSH 的会话。*

`src=` 取 `workbuddy` / `codex` / `zcode` / `dsh` / `antigravity`，省略即全部；本机没有该平台会话时页面上的对应项置灰。

`<sid>` 必须匹配 `[0-9A-Za-z_-]+` 且存在于会话索引，防目录穿越；所有输出统一 `html.escape`。

### JSON API

统一信封 `{"ok":true,"data":...,"meta":{...}}`；出错是 `{"ok":false,"error":"..."}` 加 4xx/5xx。
分页统一 `offset` / `limit`，`meta` 给 `total` / `offset` / `limit`，有下一页时给 `next` 完整 URL。

> **给数据分析程序 / Notebook / BI 取数**：完整的字段字典、时间戳量纲、pandas 示例与
> 扩展性说明见 **[docs/API.md](docs/API.md)**。本节只做人可读的接口速查。

| 端点 | 说明 |
| --- | --- |
| `GET /api/health` | 状态、`pid`、`rss_mb`、`uptime_s`、`version`、`update.state`、会话数、缓存数、`write_files=false`、同机监视器 `monitor=up\|down\|disabled` |
| `GET /api/sessions` | 全部会话摘要（含 `hit` / `miss` / `rate`） |
| `GET /api/stats` | 跨会话全量聚合 |
| `GET /api/analytics/calls?from=&to=&model=&ws=&tool=&sid=&fields=&refresh=&offset=&limit=` | 跨会话扁平调用宽表（18 列，含 `is_sub` / `root`；`sid` 精筛、`refresh=1` 强制重扫并给出数据新鲜度；字段与量纲见 `docs/API.md`） |
| `GET /api/s/<sid>` | 会话统计 + 每轮摘要 + 冷启动调用号 |
| `GET /api/s/<sid>/calls?offset=&limit=&turn=` | 调用列表（不含正文） |
| `GET /api/s/<sid>/calls/<seq>` | 单次调用：usage、缓存边界、块总数、输出段索引 |
| `GET /api/s/<sid>/calls/<seq>/context?offset=&limit=&state=` | 块清单（不含正文，可按状态筛选） |
| `GET /api/s/<sid>/blocks/<idx>?offset=&limit=&full=1` | 块全文，Range 语义（`limit` 按字符）；`full=1` 一次取完 |
| `GET /api/s/<sid>/blocks/<idx>/users` | 哪些调用带上了这个块 |
| `GET /api/s/<sid>/outputs/<seq>?seg=&offset=&limit=` | 输出全文，分段 + 分片 |
| `GET /api/s/<sid>/turns/<n>` | 某一轮的全部调用 |
| `GET /api/search?q=&sid=&scope=&limit=` | 全文搜索，返回命中位置、片段与跳转链接（块结果带 `part`） |
| `GET /api/find?q=&sid=&offset=&limit=` | 按块聚合检索：命中块、块内命中数、命中分片与直跳链接 |
| `GET /api/s/<sid>/blocks/<idx>/find?q=&offset=&limit=` | 单块内全部命中位置与所在分片（分页） |
| `GET /api/tools?sid=&view=&tool=&offset=&limit=` | 工具 usage 聚合 / Shell 程序频次；带 `tool` 时下钻到该工具的全部调用 |
| `GET /api/s/<sid>/trend?g=&offset=&limit=` | 逐调用上下文演化：按类型组成、字数、命中率、积分与相邻 delta；每行带 `compact` |
| `GET /api/s/<sid>/compact` | 压缩事件：真实 `pin`/`hit`/`credit` 与修正前后可见字数对照、`consistent` 计数 |
| `POST /shutdown` | 停止服务，供 `start.sh stop` 调用；校验 Host / Origin / Sec-Fetch-Site |

```bash
curl -s "http://127.0.0.1:8765/api/analytics/calls?limit=3" | python3 -m json.tool
curl -s "http://127.0.0.1:8765/api/analytics/calls?sid=<sid>&refresh=1&limit=500" | python3 -m json.tool
curl -s "http://127.0.0.1:8765/api/sessions" | python3 -m json.tool
curl -s "http://127.0.0.1:8765/api/s/<sid>/calls?limit=5"
curl -s "http://127.0.0.1:8765/api/s/<sid>/blocks/42?offset=0&limit=1000"
curl -s "http://127.0.0.1:8765/api/search?q=缓存冷启动"
curl -s "http://127.0.0.1:8765/api/find?q=缓存冷启动&limit=5"
curl -s "http://127.0.0.1:8765/api/s/<sid>/blocks/42/find?q=缓存"
curl -s "http://127.0.0.1:8765/api/s/<sid>/compact"
```

`/health`（纯文本 `ok`）、`HEAD`、404 / 500 都按 HTTP 语义处理；响应带
`Cache-Control: no-store`，源文件改了刷新即可看到新数据，不会拿到陈旧页。

### 配置

| 参数 | 环境变量 | 默认 | 说明 |
| --- | --- | --- | --- |
| `--port` | `TRACE_PORT` | `8765` | 监听端口，启动器同样支持 |
| `--host` | — | `127.0.0.1` | 绑定非本机地址时**必须**同时给 `--token`，否则拒绝启动 |
| `--token` | `TRACE_TOKEN` | 空 | 访问令牌；非空时所有请求都要带 `?token=` 或 `Authorization: Bearer` |
| `--idle-timeout` | `TRACE_IDLE_TIMEOUT` | `36000`（10 小时） | 无页面访问多少秒后自动停止；`0` 表示不自动停止 |
| `--no-update-check` | `TRACE_NO_UPDATE_CHECK=1` | 关 | 永久禁用更新检查；页眉开关只对本次进程生效 |
| `--cache` | — | `0`（自适应） | LRU 保留几个已解析会话；0 = `max(32, 会话数 + 8)`，上限 256 |
| `--warm` | — | 关 | 启动时预解析全部会话（约 3–7 s，换更快的首次搜索） |
| 不开浏览器 | `TRACE_NO_BROWSER=1` | — | 无头 / 自动化场景 |
| 数据目录 | `WORKBUDDY_HOME` | `~/.workbuddy` | Windows 启动器也支持 `-WorkBuddyHome` |
| 用量监视地址 | `TRACE_MONITOR_URL` | `http://127.0.0.1:8791/` | 同机监视器的地址；置空则关闭互链探测（不再尝试连接） |

Windows 的 `start.ps1` 对应参数是 `-Port` / `-NoBrowser` / `-Token`（别名 `-ShutdownToken`）/
`-WorkBuddyHome`，动作支持 `start | stop | restart | status`。

单页渲染上限在 `trace_server.py` 顶部：

| 常量 | 值 | 含义 |
| --- | --- | --- |
| `PAGE_TURNS` / `PAGE_CALLS` / `PAGE_BLOCKS` | 20 / 40 / 40 | 各列表每页条数 |
| `PAGE_SESSIONS` | 32 | 首页会话列表每页条数（多平台接入后单页基数变大，40 条会贴到 96 KB 硬闸） |
| `PART_CHARS` | 12 000 | 全文每片字数 |
| `SEARCH_MAX` / `API_MAX_LIMIT` | 80 / 500 | 搜索与 API 单次返回上限 |
| `FIND_MAX_BLOCKS` | 40 | 块检索结果每页块数 |
| `FIND_MAX_HITS` / `FIND_MAX_PARTS` | 500 / 60 | 单块最多记录多少处命中 / 导航最多列多少片 |
| `FIND_CACHE_MAX` / `FIND_CACHE_TTL` | 8 / 60 s | 检索结果缓存条数与有效期 |
| `HL_MAX` | 200 | 单片最多高亮多少处（守住单页体积） |


## 4 功能详解

### 块检索：怎么定位到具体块

全文搜索回答「哪些地方出现了这个词」，块检索回答「**哪些块含有它、块内有多少处、分别落在哪一片**」。

旧实现里 `search()` 用 `rx.search()` 只取每块第一处命中，跳转链接是 `/b/<idx>`，
一律落在第 1 片。58 万字的大块切成 49 片，命中在第 27 片就得手翻 26 次，
进去之后也没有任何高亮。现在分两层，**都不建倒排索引**：

| 层 | 做什么 | 代价 |
| --- | --- | --- |
| `search()` | `rx.search` 找首处，链接直接带 `part=<pos//PART_CHARS>&q=` | 命中即停，最快 |
| `find_blocks()` | `rx.finditer` 扫完每块，按块聚合成一行，记 `count` / `positions` / `parts` | 全量扫描，热缓存约 0.4–0.6 s |

`parts` 是命中位置整除 `PART_CHARS` 后的去重分片号 —— 不需要额外索引，
`O(命中数)` 就能把「块内第 266 137 字」翻译成「第 22 片」。打开
`/b/2387?part=22&q=Stdout`，后端只渲染这一片（12 000 字），用
**先切原文、再逐段 esc** 的方式包 `<mark>`：先 esc 整段再跑正则会把 `&amp;`
从中间切开，拼出坏 HTML。

零 JS 保持不变：命中片号是一排 `<a class="btn">`，「下一处命中」也是普通链接。
体积靠三道闸守住：结果 40 块/页、列表页每块最多 8 个片链接（超出给「全部 N 片 →」）、
单片最多高亮 200 处。实测 6 000 字全命中时 HTML 仅 8.6 KB。

结果按 `(关键词, 会话)` 缓存在进程内，8 个词 / 60 秒 TTL（与会话索引同步失效）；
翻页、回看、点进块页都不重扫 940 万字。源文件新增会话后点「强制重检」或加 `refresh=1`。


### 工具与命令聚合

`tool_stats()` 从 `calls` 里按工具名累加次数、积分、输入/输出 token 与命中率；
程序名只从 `tool_result` 块中 **Bash / Shell 类**工具的命令摘要 `c` 里提取 ——
这份摘要是 `brief(args)` 的结果，URL、搜索词、生图描述都不参与。
`prog_of()` 会跳过 `cd` / `export` / 控制流前缀段和后面还有实质命令的装饰性 `echo`，
取第一个实际程序（本机 1345 条命令以 `cd <dir> &&` 开头，不跳就会全部归成一类）。
点工具名进入下钻页，按积分降序列出该工具的每一次调用，每行直达调用详情。

**实测**（29 会话 / 5933 次调用）：20 种工具，Bash 2799 次 / 527.47 分占大头，
其后是最终回答 1338 次、Edit 812 次、Read 431 次；2797 条 shell 命令归出 173 种程序，
Top 为 `python3` 552、`ls` 251、`grep` 216。聚合结果缓存 60 秒，
首次 3.6 s（含冷解析）、之后 0.01 s；页面 8–22 KB、零 `<script>`。
程序名是 best-effort 归类，纯控制流命令会归入「(shell 控制流)」，不是精确的执行追踪。


### 上下文趋势

`trend_rows()` 用「按类型字数前缀和」把每次调用的上下文构成压到 **O(1)**：
预计算 `acc[k][i] = 前 i 块里类型 k 的字数`，第 seq 次调用的可见区间是 `[vf, ctxN)`，
取 `acc[k][ctxN] − acc[k][vf]` 就是五类组成，`pref[ctxN] − pref[vf]` 是可见总字数。
否则每次调用都遍历整个可见区间会退化成 O(C²)。

`/s/<sid>/trend` 两个维度：`g=call|turn` 按 1328 次调用或按 103 轮
（每轮取最后一次调用）；`mode=total` 按五类颜色堆叠累计组成，
`mode=delta` 墨青为增长、红色为回落，高度按 |Δ| 归一化。
柱子是 `<a href>` 包住的纯 CSS 堆叠 `<i>`，悬停用原生 `title`，
点进去直达该次调用的完整块清单 —— 零 JavaScript、每页 40 根、页面 27–36 KB。
红点标记命中率骤降的冷启动调用，琥珀点（◆）标记上下文压缩 —— 那一柱会断崖下降。
表格同步给出 Δ 字 / Δ 积分的精确数值。

**实测（最大会话）**：1328 行计算耗时 **0.025 s**；
「五类构成之和 == 可见字数」与「Δ == 相邻行之差」逐行核对，各 **0** 处不符。
可见峰值 946 336 字（归档原文 2 556 958 字），两次压缩分别造成
**−561 648 字**与 **−364 327 字**的断崖 —— 这才是上下文演化的真实形状。
（修正前的旧口径会一路涨到 240 万字并掩盖这两次下降，见下节。）
分页越界会与 `pager()` 同步夹到最后一页，不会出空表。


### 压缩感知：只算本次真正带上的块

WorkBuddy 的自动压缩会**把历史整体替换**成一条 `<cb_summary>` 用户消息。
jsonl 是 append-only，旧消息仍然留在文件里，但压缩后模型只看得到摘要 + 之后的对话。
早期版本把 jsonl 逐行都算作后续调用的可见上下文，于是出现方向性错误：
真实 `prompt_tokens` 降了 71%，工具统计的「可见字数」反而涨了 36%，
而且那个「579 969 字的最大块」其实就是压缩摘要，不是工具结果。

**修法**：`build()` 读 `providerData.isCompacted` 标记，给每次调用记一个
`vf`（visible_from，可见区间起点）。所有计算把区间从 `[0, ctxN)` 换成 `[vf, ctxN)`：

| 位置 | 修正后 |
| --- | --- |
| `call_outline` / `call_state` | 只列 `[vf, ctxN)` 的块；区间外返回 `None`，不计 hit/miss |
| 缓存边界 | 按可见区间内的相对字数定位，再换回绝对块号 |
| `block_users` | 下界 `bisect_right(ctxns, idx)`、上界 `bisect_right(vfs, idx)`，压缩后不再算「带过」 |
| `trend_rows` | `pref[ctxN] − pref[vf]`、按类型 `acc[k][ctxN] − acc[k][vf]`，仍是 O(1) |
| 冷启动断点 | 排除压缩点（命中率骤降是历史替换，不是缓存失效） |

**块一个都没删**：索引、分片、URL、全文检索全部不变，压缩前的旧块照样能打开看。
只是不再计入后续调用。前缀和 `pref` 是全局的，区间字数仍是一次减法，没有新增索引。
静态生成器 `trim()` 会把 `vf` 与 `ctxN` 同步平移，离线页口径一致。

**口径区分**（压缩过的会话两者会差很多）：

| 指标 | 含义 |
| --- | --- |
| `chars` / 归档原文 | 全部块的总字数，含已退役但保留供检索的历史 |
| `visible_peak` / 可见峰值 | 单次请求真正带上的最大字数 |
| `visible_last` / 末次可见 | 最后一次调用带上的字数 |
| `retired_chars` | 被压缩替换掉的旧块字数 |
| `pin` / `hit` / `credit` | 直接取自 `rawUsage`，**从未被这个修正改动** |

#### 人工校验页 `/s/<sid>/compact`

每个压缩事件把三行真实账单与两行统计并排列出，可逐条核对：

| 指标 | 压缩前 | 压缩后 | 变化 |
| --- | --- | --- | --- |
| 真实输入 token（接口原值） | 508 970 | 147 131 | −71% |
| 真实缓存命中率 | 100.0% | 23.3% | −77 pp |
| 真实积分 credit | 0.20 | 1.63 | +1.43 |
| 修正前可见字数（旧口径） | 879 126 | 1 198 027 | **+36%（错）** |
| 修正后可见字数 `[vf,ctxN)` | 879 126 | 317 497 | **−64%（方向一致）** |

全库 8 个压缩点（3 个会话）**8/8 方向一致**：修正后可见字数与真实输入 token 同号变化。
`scripts/selftest.py` 把这条方向性、旧块仍可打开、区间外返回 `None`、
真实 `pin` 不受影响、未压缩会话 `vf` 全 0 都固化成断言。
页面只比方向不比幅度 —— 可见字数是字符数、真实输入是 token，两者不可换算。

连续两次压缩、中间没有调用时，前一份摘要立刻被覆盖，页面会标出来，
免得看起来像算重了。压缩事件也能说明一部分原先被误判的「冷启动断点」。

#### 独立复核（不依赖本工具代码）

`scripts/verify_compact.py` 完全不 import 本项目，直接从 jsonl 逐行重算
「旧口径持续累加」与「压缩点重置可见量」两套字数，并打印 `rawUsage` 原值：

```bash
python3 -B scripts/verify_compact.py                # 全库
python3 -B scripts/verify_compact.py 9367d786       # 只看某个会话
```

输出可与 `/s/<sid>/compact` 页面逐条对照。本机实测 8/8 个压缩点方向一致，
例如最大会话第一次压缩：真实 `pin` 508 970 → 147 131（−71%），
旧口径 881 344 → 1 199 199（**+36%，错**），新口径 881 344 → 317 855（**−64%**）。
（独立脚本的字数与页面有千分之几的差异，因为它按 jsonl 原始消息文本计数，
不复用 `build()` 的分块规则；方向和量级一致即可。）


## 5 实现与维护

### 实现要点

四层都在 `trace_server.py` 一个文件里；`gen_trace.py` 只提供解析原语（`build`、
`scan_all`、`brief`、`cmd_html`、`seg_user`），两个模式共用同一套口径。

**数据层：一次解析，全文常驻。** `Store.sessions()` 常驻会话索引（60 秒或
`/?refresh=1` 失效），从 `workbuddy.db` 补 `cwd` / 标题，从 jsonl 补统计与按模型拆分的输入
token（按 `providerData.model` 分组，展示名取全库得票最多的写法）。索引按**文件**做增量缓存：
每个 jsonl 以 `(mtime_ns, size)` 为签名，未变动的会话直接复用上次摘要，只重读正在追加的那个文件；
全库签名未变时返回同一个索引列表对象，`rank_rows` / `rank_sorted` 等下游缓存继续命中。
实测 35 个会话全量 2.5 s，数据未变时刷新 7.7 ms、单文件变更 15 ms。db 不可读时只影响标题 / 工作区的兜底，
模型环与所有 token 统计照常可用。
`Store.get(sid)` 第一次访问某会话时调 `build(path, full=True)`，最大会话解析 0.69 s；
`_derive()` 一次算好 `pref[]` 累积字数前缀和、`ctxns[]` 每次调用前的块数、
`by_turn` 归属、冷启动断点与全量 KPI。**不建倒排索引、不落盘、不改源文件。**
服务启动后另起后台线程预热全部会话，`/stats`、`/rank` 这类全量页首访不必再等冷启动。

**计算层：重活全在后端。**

| 函数 | 做的事 | 复杂度 |
| --- | --- | --- |
| `call_state(d, seq, i)` | 第 seq 次调用里第 i 块是命中 / 未命中 / 跨边界 | **O(1)**，用前缀和比边界，不展开上下文 |
| `call_outline(d, seq)` | 本次带上几块 / 多少字 / 命中比例 / 边界落在第几块 | 边界用 `bisect` 定位 |
| `block_users(d, idx)` | 哪些调用带上了这个块 | `bisect_right(ctxns, idx)` |
| `block_use_counts(d)` | 一次算出**每个块**被多少调用携带（区间差分 + 前缀和） | **O(B + C)**，替代逐块两次二分 `O(B log C)`；本机 3906 块实测 3.6 ms vs 43 ms |
| `global_stats()` | 跨会话聚合、最贵调用、最贵块 / 最大块、冷启动断点、单价 | 内存遍历一次 |
| `search()` | 940 万字原文里找关键词，返回片段与跳转链接 | `re.compile(escape(q), I)` 直接扫原文，不复制小写副本 |

**前端：为什么最终渲染得很少。** 浏览器只做三件事：显示 HTML、点链接、原生
`<details>` 折叠。没有虚拟滚动库、没有一次性注入的大 JSON、没有前端模板。
关键是**正文不进列表页** —— 调用详情页只列块的「序号 / 状态 / 类型 / 标题 /
字数 / 命令摘要」，点进去才由 `/b/<idx>` 单独返回一片正文。同一个 58 万字的大块
无论被 800 次调用带上，列表页都只出现一行引用，全文放在自己那一页分 49 片。

**前端视觉：零脚本也能有多视图。** 图形全是服务端算好的 CSS / SVG 属性字符串，
没有图表库、没有 canvas、没有 `<script>`，也不新增一次全库遍历：

| 手法 | 落点 | 开销 |
| --- | --- | --- |
| 设计令牌 + 深浅色 | `CSS` 的 `:root` 与末尾 `prefers-color-scheme` media；主色 `--accent` 为低饱和墨青，文字链接用 `--link` / `--link-h` 并有全局 `a` 兜底；分类色 `--p0..--p4` 同时供行内 style、SVG 与渐变 | 基础 CSS 每页固定 +1.4 KB；行内颜色不再写死，深浅色各切一次 |
| 连续数字带与概览面板 | `kpi()` 先用 `kpi_cols()` 按项数选列（6/7/4…），再用 `kpi_weights()` 按每格「文字宽度估算」输出 `--kcols` 的 `fr` 表：CJK 记 1em、西文 0.56em，同一列的多个单元格取最宽值，加固定底盘并按 2.6 倍封顶。grid + 1px 间隙露出底色当分隔线，数值 `white-space:nowrap`；首页 `CSS_INDEX` 的 `.hero` 再把 KPI 与三张图合成一块面板、细竖线分栏 | 列数固定后每行填满，列宽随内容伸缩（28 项实测 1 : 1.9），窄屏 3 列 / 2 列自动降级；纯服务端算宽度，无脚本 |
| 工作区递归卡片 | 第三列的「父目录 → 工作区」树收进原生 `<details class="wsfold">`，收起时是**三行树状摘要**（`N 个 parent 目录` / `├─ M 个工作区` / `│ └─ K 个会话`，逐层右移、连接符等宽对齐）+ 分隔线下的**按 parent 目录 · 会话分布色带**（每段一个 parent，段宽 = 该目录会话数，色深按排名连续递减，与月历共用单色连续明度语言；`[data-tip]` 给目录名与绝对数），展开才铺开完整树（父目录最多 8 个、每个最多 4 个子项，其余折叠计数） | 零 JS；三块分别是「按平台环 / 按时间月历 / 按目录色带」三种切分，右列不再靠截断目录名的残缺文字凑高度；三列主内容由 `.ovbody` 吃掉剩余高度垂直居中，图例行数 / 平台数变了也能自适应 |
| 构成环 | `compose_bar()` 用 `stroke-dasharray` 画 5 段，配明细行与 ≈ 口径标注 | 5 个 `<circle>` |
| 渐变色带柱 | `gradient_segments()` 只输出 5 个累计百分比 `--s0..--s4`，渐变本体写在 `.trend a i` 一条规则里 | 40 根柱从约 200 个 DOM 降到 40 个，趋势页反而更小 |
| 热力图 / 块地图 / 走势线 | `activity_heatmap()` 复用已缓存的会话索引；`block_treemap()` 只在 `/map` 页排序一次块列表；`visible_series()` 直接读 `_derive()` 的前缀和 | 不新增索引、不缓存大对象 |
| 按需 CSS | `page(need=...)` 显式声明 + body 里 `class="viz"` / `hm` / `map` / `chart` 探测，二者取并集；首页固定声明 `need=("index",)` | 检索 / 全文页不带图表 CSS；空库首页也不会丢 `.hero` / `.toolbar` |
| 首页分页 | `v_index()` 先排序再按 `PAGE_SESSIONS=32` 切片，`clamp_p` + `pager` 保留 `sort` / `ws` 参数 | 单页体积与会话总数无关（400 会话仍 46.8 KB） |
| 缓存容量 | `Store(0)` 自适应 `cap = max(32, 会话数 + 8)`，上限 256；索引刷新时同步 | 避免 cap < 会话数 导致的全库重解析（33 会话 / cap 32 时 /stats 约 5 s → 40 ms） |
| 过渡 | `@view-transition{navigation:auto}` 跨文档淡入（root 只做 opacity，整页快照不做位移）、`.kpi` 单独 `view-transition-name` 做数字区 morph、`@keyframes` 入场覆盖数字带 / 工具条 / 检索区 / 分段控件 / 入口卡 / 会话分组 / 图表卡，按 40–140 ms 错峰、`::details-content` 展开高度渐变；构成环各段按起始角度错峰生长、折线用 `clip-path` 从左往右揭开（不用 dash，`non-scaling-stroke` 下 dash 会按屏幕像素切段）、渐变色带柱 `scaleY` 拉起；交互过渡用 `--ease: cubic-bezier(.22,.68,.24,1)`，入场用 `--ease-in: cubic-bezier(.4,0,.2,1)`（整段可见，前倾曲线会把 0.5s 看成 100ms 硬切），淡出 200ms / 淡入 460ms / 入场 520ms / 展开 480ms；动画用 `backwards` 填充，结束即释放合成层 | 纯 CSS，服务端零开销；比旧版少 20+ 个同时活动的动画，兆芯集显实测首页 28 → 42 fps、p50 33.3 → 16.7 ms；`prefers-reduced-motion` 与打印一并关闭 |
| 返回上一层 | `back_link()` 从面包屑倒数第二项**往前找第一个带链接的层级**（不带 `ref` 的块全文页中间一级无链接，会回退到会话概览），输出固定胶囊 + 页脚文字链接 | 一处推导覆盖全部视图，每页多一个 `<a>` |
| 命中块折叠 | `cache_hit_span()` 用前缀和 + `bisect` 求命中前缀 `[lo, hi]`，`hit_fold_html()` 输出原生 `<details>`；折叠态为紧凑胶囊、展开态铺全宽，箭头旋转 + 高度渐变 | O(log B) / 次，不逐块遍历 |
| 轮来源标签 | `gen_trace.user_kind()` 按 `isCompacted` / `isSummary` / `<cb_summary`、`<task-notification` / `<task-id>`、`isMeta`、`startsNewUserRequest` / `<user_query` 依次判定；`user_disp()` 给非真人输入一句可读摘要，`q` 原文保留供全文检索；`turn_chip()` 输出标签，`v_session` 按 `?kind=` 筛选 | 复用解析时已在手的字段，零额外遍历、零新增索引 |
| 静态模式同步 | `gen_trace.render()` 的每轮概要同样显示类别标签与可读摘要 | 离线兜底口径一致 |
| 子代理标注 | `scan_all()` 在同一次逐行遍历里记 `isSubAgent` / `agent` / `rootRequestId` / 首条时间戳 / `Agent` 调用的时间与 `conversationRequestId`（`agent_reqs`）；`subagent_relations()` 先用 `rootRequestId` 精确匹配，匹配不到再退回 5 秒时间窗，会话列表按结果打「子代理」/「N 个子代理」标签 | 零额外全库遍历；精确匹配 O(子代理数)，只有未命中的才走时间窗；无子代理时无标签，页面不多一块高度 |
| 首页全库画像 | `index_overview(ss, focus)` 按视图分发：`focus` 为空（全部）走 `_platform_charts()` 输出平台拼接环 + 月历热力图，非空走 `_model_charts()` 输出模型环 + 同款月历（平台色）；`_workspace_cell()` / `_donut_cell()` / `_overview_shell()` 复用外壳。只聚合 `STORE.sessions()` 的 `src / models / model / days / mtime / ws / pin`。平台环对 <1.2% 的段做弧宽保底后等比归一，图例仍给真实占比；模型环按占比 ≥1% 筛选主模型、其余并入「其他 N 个模型」。热力图走 `_by_day()` → `_cal_window()`（近 `CAL_MONTHS=3` 个自然月）→ `_cal_block()`：每月 7 列 × 6 行方格、`opacity=0.10+0.90*√(v/窗口峰值)` 做**连续**色阶，补位与未来日期只占位不显示、无记录才留 `--track` 实底；全部视图格子涂全天合计，`[data-tip]` 气泡给日期与各平台输入 token | 零额外全库遍历、零新增索引、不依赖 `workbuddy.db`；旧索引无 `days` 时回退 `mtime` 兜底；悬停零 JS |
| 同机互链 | `monitor_url()` 用 `http.client` 直连 loopback 的 `/api/ping`（不走 `http_proxy`、150 ms 超时），成功与失败都按 `MONITOR_TTL` 缓存；`monitor_link()` 只在探测通过时输出 `<a target="_blank" rel="noopener">` | 每 15 s 最多一次本地连接；不通时输出 0 字节，页面不留死链 |
| 版本与更新提示 | `_read_version()` 依次取 `TRACE_VERSION`（单文件 bat 注入）→ 程序目录 `VERSION`（deb 装到 `/usr/share/token-trace/VERSION`）→ `scripts/VERSION`（源码运行）→ `dev`；`UPDATE["auto"]` 默认 `False`，`check_update()` 只在开关打开后由 daemon 线程查一次 GitHub `releases/latest`（5 s 超时），结果只写模块级 `UPDATE` 字典；`update_newer()` 按数字元组比较，`update_banner()` 只读缓存渲染；页眉顶行 `update_tools()` 画开关 + 当前版本 + 检查更新按钮 + 结果浮窗，开关关闭态经 `#upd-confirm` 的 `:target` 弹确认层（`.upd-scrim` 独立遮罩层可点空白关闭，`blur(4px)` 轻模糊 + `.upd-card` 圆角卡片一次 `updRise` 上浮，标题/说明/按钮三级分层；`prefers-reduced-motion` 下停动画）；`/update-toggle?on=0\|1` 切 `UPDATE["auto"]`（关闭时清结果、开启时后台查一次）后 303 跳回同源 Referer，`/check` 查完同样 303 回来源页带 `#upd-result`，由 `#upd-result` 浮窗渲染已是最新 / 有可用更新 / 失败 / 禁用四种结果，不再出独立结果页；胶囊内只分两区一线（一道 `.upd-sep` 分开自动开关与版本区），外壳上下 padding 3px / 圆角 9px + 莫兰迪灰绿底（`--upd-bg` / `--upd-bd`，明暗双主题，与纯白主背景拉开），压窄整条高度，版本区是灰底细边框药丸 `.upd-ver`（`--track` 灰底 + `--upd-bd` 细边框、hover 填实色）+ `.upd-cur`「当前版本 `<code>vX</code>`」说明（版本号同走灰底 + 细边框的 markdown 行内代码风格：等宽字 + `--track` 底 + `--upd-bd` 描边 + 2px 小圆角 + 紧凑 padding，复用全局 `code` 样式并局部覆盖）；页脚去掉重复目录导航，`version_link()` 输出 `.foot-brand` 品牌签名（项目名等宽加粗 + 版本徽章，左边框与说明文字隔离）+ © 署名双链接（`ZHIHU_URL` / `GITHUB_URL`） | 零 JS、零新增依赖；页面永不等待网络；新安装默认不联网，`--no-update-check` / `TRACE_NO_UPDATE_CHECK=1` 强制禁用且开关置灰；任何失败静默 |
| 统一检索 | `search_box()` 用 `radio + label` 分段开关（无 `id`、无脚本、同页可复用），固定 form action，`v_search()` 按 `mode` 分流到 `v_find()` | 零 JS、零新增路由；分页仍直连 `/find` |
| 按需 CSS（续） | `CSS_FOLD` / `CSS_NAV` / `CSS_INDEX` 分别按 `hitfold` / `navgrid` / `ovgrid` 注入 | 只有用到的页面才带对应图表样式 |
| 降级 | 渐变色标不被老浏览器识别时回落纯色轨道（柱高与链接不变）；`prefers-reduced-motion` 关动效；数据不足显示统一空态 | 信息不丢，静态预览仍可读 |

静态模式（`gen_trace.py`）保留自己那套内联样式，继续作为浅色离线兜底，
与完整模式的视觉增强互不影响。

**跨平台要点。** 两个核心 Python 文件只依赖标准库：

- 数据目录由 `data_dir()` 统一解析，优先级 `WORKBUDDY_HOME` > `~/.workbuddy` >
  （仅 Windows）`APPDATA` / `LOCALAPPDATA`；
- sqlite 只读连接用 `Path.as_uri()` 生成 `file:///C:/...?mode=ro`，
  避开 Windows 路径里的反斜杠与盘符；
- `/api/health` 的 `rss_mb` 在 Windows 上走 `ctypes` 调 `GetProcessMemoryInfo`，Linux 仍读 `/proc`；
- 会话扫描用 `Path.rglob("*.jsonl")`，不依赖路径分隔符，也能覆盖多层目录；
- 启动器用 `python.exe -WindowStyle Hidden`，不用 `pythonw.exe`
  （后者 `sys.stdout` 为 `None`，会让 `print()` 崩）；
- `PYTHONUTF8=1` 避免 Windows 控制台中文乱码，两个 `.ps1` 以 UTF-8 BOM 保存，
  供 PowerShell 5.1 正确读取。

### 仓库内容

| 文件 | 作用 |
| --- | --- |
| `trace_server.py` | 完整模式：数据层 + 计算层 + HTML 渲染 + JSON API + HTTP 服务；运行期零写盘 |
| `gen_trace.py` | 解析原语 + 静态模式生成器；`build(path, full=True)` 供服务复用 |
| `start.sh` / `install-desktop.sh` / `token-trace.desktop` | Linux 一键启动、启动器安装与模板 |
| `windows/` | Windows 版 `start.cmd` / `start.ps1` / `install-shortcut.ps1`，可选签名入口 `sign-release.ps1` |
| `scripts/` | 发行构建（`build_win_bat.py`、`build_deb.sh`、`build_deb.py`、`release.sh`、`VERSION`）、回归自检（`selftest.py`）、独立压缩校验（`verify_compact.py`）、演示数据生成（`make_demo.py`，虚构排查会话）、图标生成（`make_icon.py`）、校验清单（`make_checksums.py`） |
| `assets/` | `TokenTrace.ico`（内嵌进单 bat、供快捷方式用）与 `token-trace.png`（Linux hicolor 图标） |
| `docs/` | `API.md`（程序接入指南：字段字典、量纲、pandas 示例与扩展性评估）；`architecture.svg` / `architecture.mmd` 架构图与图源；`demo.png`（会话索引）、`demo-session.png`（会话概览）与 `demo-stats.png`（全局统计）界面截图，均由 `scripts/make_demo.py` 的虚构数据渲染 |
| `REVIEW_CHANGES.md` | 安全与跨平台改造的分阶段变更记录 |
| `.gitignore` | 排除含会话原文的静态页与运行时产物 |
| `trace/` | 静态模式产物（不入库），随时可由 `gen_trace.py` 重建 |

**刻意不入库**：`trace/*.html`（约 45 MB，内嵌会话原文、工作区绝对路径与工具输出全文，
隐私密度最高）、`__pycache__/`、`*.pyc` / `*.log` / `*.bak*`、临时单页输出，
以及 `patch_cli.sh`（本机系统补丁，与工具无关）。代码里的本机绝对路径都已去掉，
文档只保留聚合统计，不含会话 id。

仓库地址：<https://github.com/The-garden-of-sinner/token-trace>（分支 `main`）。


### 维护：路由声明与自检

`trace_server.py` 里的 `ROUTE_SPEC` 是 **37 条**（19 HTML + 18 JSON）路由 / 端点的单一事实源。
每条声明带 `pattern`（HTML 正则）、`view`（处理函数）、`route`（文档路径）、
`doc`（说明）与 `sample`（自检样例）；`HTML_ROUTES` 分发表和 `/api` 文档页的两张表
都从它生成。新增端点只需加一行，不会再出现「页面能开但文档没写」或反过来。

```bash
python3 -B scripts/selftest.py                    # 310 项检查
TRACE_TEST_PORT=8901 python3 -B scripts/selftest.py
```

自检脚本起临时服务（默认 8899）后依次核对：声明无重复且与分发逐条一致、
全部 view 可调用、19 个 HTML 路由的状态码 / 单页 ≤ 96 KB / 严格零脚本
（`<script>`、内联事件、`javascript:`、外链资源与 `<link>` 全为 0）/ 页脚体积与
实际响应一致、18 个 API 的 `{ok:true}` 信封、`/api` 文档覆盖全部声明、
**压缩感知专项**（方向一致、旧块仍可打开、区间外返回 `None`、
真实 `pin` 不受影响、未压缩会话 `vf` 全 0）、7 个分页路由 `p=999` 不出现空表、
首页放大索引 33 / 132 / 400 会话均 ≤ 96 KB、空库首页样式完整、
缓存容量自适应、命中块折叠后块行不丢、
运行期零写盘与 `write_files=false`。结束自动 `POST /shutdown` 退出，
有失败返回 1。分页统一走 `clamp_p()`，与 `pager()` 同步夹取页码。

实测本机一次跑完 **310 项全绿**，19 条 HTML 路由全部 200、零脚本，最大单页 64.1 KB（`/search?q=token`，96 KB 硬闸内）。
其中「真实累计输入 token」一项改为在主进程独立累加 `rawUsage` 原值后与 `build()` 结果比对：
早期版本拿服务子进程与主进程的两次解析互比，遇到会话文件正在写入时会偶发误报，
现在既不受数据漂移影响，也真正验证了「压缩修正没有改动真实账单」。


## 6 实测与口径

### 实测数据

#### 完整性与页面体积

> 测量环境：本机 WorkBuddy 数据（2026-11-05 前后，29 个会话）；取调用数最多的一个
> （完整解析 1328 次调用 / 2575 块 / 256 万字；口径见「数据来源与口径」）。
> 下表是那时的样本快照，数字随新会话增长；2026-11-06 复核时全库已增至 32 个会话 /
> 32 个会话文件 / 9.89 亿输入 token，页面上的统计全部实时重算，不是写死的结论。

**内容可达性**

| 项目 | 结果 |
| --- | --- |
| 调用详情页 | 1328 / 1328 全部 200 |
| 块全文页 | 2575 / 2575 全部 200 |
| 最大块 | 579 969 字 / 49 片，逐片拼回与 API 全文逐字一致（这个块本身是压缩摘要，见「压缩感知」） |
| `<script>` 标签 | 全部页面 0 个 |
| JSON 端点 | 18 / 18 返回 `{ok:true, data, meta}` |

**单页体积**

| 页面 | 大小 | 标签数 |
| --- | ---: | ---: |
| 索引 `/` | 23.2 KB | 372 |
| 全局统计 `/stats` | 32.2 KB | 517 |
| 搜索结果（80 条） | 52.9 KB | 515 |
| 会话页 | 24.7 KB | 351 |
| 调用详情（1328 页，中位） | 27.7 KB | — |
| 块全文分片 | 17.2 KB | 113 |
| 块检索 `/find`（40 块/页） | 39–41 KB | — |
| 命中片并高亮 `/b/2387?part=24&q=` | 29.9 KB | — |

**块检索实测**（29 会话 / 940 万字）

- 全库 `缓存` 命中 403 个块 / 1 071 处；`Stdout` 2 792 块 / 2 932 处；`token` 2 057 块 / 7 644 处；
- 最大块 579 969 字里 `Stdout` 命中 4 处，分布在片 22 / 24 / 27，首个位置 266 137 字；
- 直接打开 `?part=24&q=Stdout` 落在第 25 片并高亮，页内给出「下一处命中」；
- 首次检索 **3.5 s**（含冷解析 29 个会话），同词翻页 **0.012 s**；
- `q=amp` 不产生破损 HTML 实体；6 000 字全命中时高亮封顶 200 处、HTML 8.6 KB。

对照静态模式：同一会话只保留 150 次调用就要 1.9 MB 单页；按同口径不裁调用数生成
约 220 MB、最大单页 4.6 MB。完整模式把单页压到 10–67 KB，同时把 1328 次调用和
2575 个块全部变成可访问的 URL。

**旧静态模式的四处裁剪，完整模式全部取消：**

| 旧限制 | 完整模式 |
| --- | --- |
| `MAX_CALLS=150`，超长会话只留最近 150 次 | 全部调用可访问，40 条/页翻 |
| `MAX_TEXT=3000`，块正文截到 3000 字 | 原文全存，12 000 字/片翻完 |
| `PREVIEW=600` / `INLINE_BLOCKS=3`，其余只给标题 | 块清单全列，正文点开即完整 |
| 无搜索、无筛选 | 全库全文搜索 + 状态筛选 + 排序 |

#### 磁盘与内存

**运行期零写盘。** 服务里没有 `open(...,'w')`、没有日志落盘、没有缓存文件、没有数据库写入；
读源数据只有只读 `open()` 与 `sqlite3 mode=ro`，页面直接经 socket 返回。启动时在
`import gen_trace` 之前设 `sys.dont_write_bytecode = True`，连 Python 默认会写的
`__pycache__/*.pyc`（实测 141 KB）都不再产生。静态模式会写 `trace/`（约 45 MB），那是它的产物。

> RSS 是进程真正驻留在物理内存里的页，Linux 读 `/proc/<pid>/status` 的 `VmRSS`；
> 不含 VSZ 里预留未驻留的部分。共享库按进程各算一份，Python 释放对象后分配器通常
> 不把 arena 归还系统，所以 **RSS 不下降不等于泄漏**，看趋势才有意义。

**两轮共 600 个请求**（索引、统计、搜索、6 个会话的会话页 / 调用页 / 块页 / API）

| 时刻 | RSS | 缓存会话 | 目录字节 | 文件数 | `__pycache__` |
| --- | ---: | ---: | ---: | ---: | --- |
| 刚启动（`--warm` 预热 29 会话） | 88.0 MB | 29 | 46 332 588 | 32 | 不存在 |
| 第 1 轮 300 请求后 | 88.7 MB | 29 | 46 332 588 | 32 | 不存在 |
| 第 2 轮 300 请求后 | 88.7 MB | 29 | 46 332 588 | 32 | 不存在 |

磁盘 0 字节、0 文件变化；RSS 只涨 0.7 MB（Python 堆的一次性分配），第二轮完全不涨。
压测里的 5 个 404 是同一个越界 URL（某会话只有 1 次调用，请求 `/c/2`），属正确边界行为。

**88 MB 花在哪**（测量进程稳态 84.3 MB / VSZ 116.1 MB）

| 组成 | 大小 |
| --- | ---: |
| Python 解释器 + 标准库基线 | 19.9 MB |
| 模块代码、常量、29 个会话索引 | 7.4 MB |
| 会话全文与派生索引 | 57.1 MB |
| └ 去重后的原文字符串 13 441 个 | 30.2 MB |

剩余约 27 MB 是 dict / list / `pref` 前缀和 / `by_turn` 等容器开销；运行中的服务
比测量进程多约 4 MB（HTTP 线程栈与请求期堆峰值）。占 15.1 GiB 内存的 0.57%，
只访问 1 个最大会话时是 60.6 MB。

**`--cache` 的默认值是自适应的，这一点很关键。** `/stats`、块检索这类路径要逐个访问
全部会话；如果 cap 小于会话数，LRU 每轮淘汰的恰好是下一轮开头要用的会话，缓存等于
完全失效。实测 33 个会话时 `--cache 32` 让 `/stats` 每次都重新解析全部会话（约 5 s），
`--cache 33` 降到 40 ms 量级；本机 11 个会话用 `--cache 2` 复现同一现象
（每次约 300 ms，默认自适应后降到 3–17 ms）。所以默认
`cap = max(32, 会话数 + 8)`，上限 256；会话数超过上限时才退回 LRU，代价是 `/stats`
每次重新解析超出部分。

**`--cache` 不是内存硬上限。** 实测 `--cache 4` 遍历完 29 个会话后，逻辑上只留 4 个，
RSS 仍是 84.0 MB —— Python 不把 arena 归还 OS。它限制的是缓存条目数与重复解析，
不是进程峰值；想真正压低驻留得限制峰值（少用会遍历全部会话的 `/stats`）或重启服务。

`GET /api/health` 随时会自报 `pid` / `rss_mb` / `uptime_s` / `cached_sessions` / `write_files`。

#### 渲染性能（兆芯集显帧率）

页面是零 JavaScript 的服务端渲染，没有常驻渲染循环：静止时浏览器不重绘，
**「帧率」只对入场动画、滚动和跨文档过渡这几个窗口有意义**。测量环境：
银河麒麟 V10 SP1 / 兆芯 KX-U6780A（8 核）/ C-960 集显 / Chromium 128 /
1248×580 窗口 / `devicePixelRatio=1.5` / 34 个会话、5040 次调用、91 MB jsonl。

方法：抓真实首页 HTML（0 个外链，可离线完整渲染）→ 在 `<style>` 之前注入
`requestAnimationFrame` 采样器（保证早于 CSS 动画启动）→ `file://` 在桌面 Chromium
打开（不改项目代码、不写仓库）→ `PerformanceObserver` 采 `long-animation-frame` /
`longtask` → 结果写进 `document.title` 用 `xdotool getwindowname` 读回。
四阶段对照：**R** 真实加载入场 / **I** 动画结束后空闲 / **P** 强制重播动画 /
**S** 持续滚动，连测 3 轮。

| 阶段 | 冷加载 run1 | 热缓存 run2 / run3 | p50 / p95（run3） |
| --- | ---: | ---: | --- |
| R 加载入场 | 28.4 fps | 44.5 / 47.6 fps | 16.7 / 16.8 ms（104 帧，掉 5 帧） |
| I 空闲基线 | 60.0 fps | 60.0 / 60.0 fps | 16.7 / 16.7 ms（0 掉帧） |
| P 强制重播动画 | 27.6 fps | 60.0 / 60.0 fps | 16.7 / 16.8 ms（0 掉帧） |
| S 持续滚动 | 42.0 fps | 60.0 / 60.0 fps | 16.7 / 16.8 ms（0 掉帧） |

稳态 **60 fps 满帧、零掉帧**：36 个活动动画 / 596 个 DOM 节点 / 248 条 CSS 规则下，
空闲、热缓存动画重播、持续滚动都是 p50 16.7 ms。冷加载 `max` 300–417 ms 的
长帧来自 HTML 解析、首次布局、SVG/CSS 初始化与字体的一次性开销（18 次
`long-animation-frame`），不是动画本身——热缓存后 R 从 28.4 fps 回到 44.5–47.6 fps，
p95 回落到 16.8 ms；run1 的 P/S 低帧是脚本在冷加载末尾强制 `cancel()+play()`
重播 36 个动画、与首次布局叠加造成的测量放大。

同一数据集上 18 条 HTML 路由全部 200、0 个 `<script>`，最大页 63.5 KB
（`/s/<sid>/search`），仍在 96 KB 硬闸内；`/stats` 三次连续访问 67 / 94 / 61 ms
（v1.1.2 的 `--cache 32` 同期是 4847–5882 ms，约 80 倍）。

> 局限：`file://` 下取不到 FCP；帧率只在这台兆芯集显 + Chromium 128 + 1248×580
> 窗口测得，独显 / 高分屏会不同；跨文档 `@view-transition` 未单独逐帧计时。

**2026-11-15 复测（119 个会话 / 945 个 DOM 节点 / 361 条 CSS 规则）**：稳态
fps 50~58（上限 60）、全程 34~39（被首屏长帧拉低，不是持续掉帧）、p50 16.7 ms、
最长帧 233~350 ms、FCP 488~685 ms、LoAF 最长 216~284 ms。服务端 RSS
**224.2 MB**，60 次 1 秒采样 min=max（119 会话索引常驻，渲染零额外分配）；
页面 JS heap 9.5 MB used / 9.5 MB total。浏览器渲染进程 RSS 读不到——本会话
`/proc` 受 PID namespace 隔离，窗口 PID 的 `status` 不可见。

首屏启动层做了一组 A/B（仓库外一次性注入 rAF/LoAF 采样器，每组 2~3 轮）：

| 变体 | 全程 fps | 稳态 fps | 结论 |
| --- | ---: | ---: | --- |
| 不处理（基线） | 38.0 | 56.9 | 参照 |
| **启动层（采用，4 个有限次动效）** | 35.6 | 54.7 | 基本持平，DOM +10 节点、CSS 规则数不变 |
| 启动层 + 无限循环动效 | 34.6 | 39.1 | 否决：遮罩隐藏后无限动画仍在推进 |
| 12 组入场动画整体延后 .42s | 35.6 | 47.0 | 否决：最晚一批结束在 1.24s，溢出稳态窗口 |

**2026-11-21 复测与修正（1050×618，同一台机器）：**

| 变体 | 全程 fps | p50 / p95 | FCP | 结论 |
| --- | ---: | ---: | ---: | --- |
| 遮罩整层 `opacity` 淡出（旧实现） | 32.8 | 16.7 / 66.7 ms | 781 ms | 全屏 65 万像素的不透明度动画，集显上很贵 |
| **只让内部文字淡出、遮罩到点直接 `visibility:hidden`（采用）** | **47.2** | 16.7 / 33.3 ms | 457 ms | 与「完全不显示启动层」的 47.3 fps 持平 |
| 不显示启动层（对照） | 47.3 | 16.7 / 33.3 ms | 460 ms | 参照 |

遮罩底色与页面底色同为 `var(--bg)`，所以到点直接隐藏看不出跳变，淡出交给中间那 44px
的 logo 与两行文字自己。这一改把首页从 32.8 fps 拉回 47.2 fps，p95 帧间隔减半。

两个关键结论：

1. **零 JS 也能「加载完成后切」**。长帧期间浏览器本来就不提交新帧，CSS 动画
   按文档时间线走到点后，第一次可见的绘制恰好是长帧结束后的那一帧。实测最长帧
   结束 483~533 ms、动画结束 875~1186 ms，撤除始终晚于长帧，不需要 `load` 事件，
   也不用一行 `<script>`。
2. **遮罩层的动画必须有限次数**。`visibility:hidden` 不会暂停无限循环动画，
   实测把稳态 fps 从 56.9 拖到 39.1。四个动效（彩环旋转 / 三点呼吸 / 整层淡出 /
   内层退场）一律在 `.85s` 内结束，撤除后页面不留任何活动动画。另外测量脚本里
   逐帧 `getComputedStyle` 的轮询本身会强制样式重算、且基线组会短路跳过，
   也会污染 A/B，已从探针里去掉。
3. **「稳态 fps 略低」是统计窗口口径，不是持续掉帧**。把稳态起点从 1200 ms
   挪到 1500 ms 后，两组都是 60.0 / 60.0 / 60.0。差异全部来自 1200~1500 ms：
   启动层是全屏不透明层，盖住期间被遮挡的主页内容会被省略绘制，撤除那一刻
   整个视口第一次真正光栅化、四个动画同时收尾、合成层销毁，产生 1~4 个
   20~50 ms 的帧和 1~2 个 70~99 ms 的 LoAF。实测撤除最晚的轮次
   （`bootEnd` 1211 ms）稳态 53.5 / 4 个长帧；撤除较早的轮次（1035 ms）稳态
   直接 60.0 / 零长帧。这次一次性开销正好落在淡出动画里，主观上不易察觉；
   要看「持续性能」应看 1500 ms 之后的口径。**推论**：A/B 的稳态窗口起点必须
   避开被测事件的发生时刻，否则一次性开销会被读成持续退化。


### 数据来源与口径

全部来自本地文件，只读、不写盘；除「自动检查更新」这一条可关闭的外联外不联网；五个源的路径与粒度见 [支持的数据源](#支持的数据源)。

**各平台的口径与坑**（都是实测得出，不是推测）：

- **Codex** 的 `token_usage_record.usage` **就是本次调用增量**，累计值在 `turn_token_usage` /
  `thread_token_usage`；对 usage 再差分会重复计数。老版本只有 `event_msg/token_count`
  时才回退差分，且两者不混用。
- **Codex 的 resume 分片**：同一会话每次 resume 会新开一个 rollout 并重放历史，`scan()`
  按 `session_id` 分组、按 `(ts, pin, pout, model)` 去重后合并，否则同一次调用会被重复计入。
- **压缩文件**：Codex 的 `.jsonl.zst` 与 DSH 的 `.jsonl.zstd` 都走 `sources/_zstd.py` ——
  ctypes 直连系统 libzstd（Linux `libzstd.so.1` / macOS `.dylib` / Windows `libzstd.dll`、
  `zstd.dll`，含 PATH 与常见安装位置），找不到再退 `zstd` 命令行，仍不引入第三方包。
  `rglob("*.jsonl")` 匹配不到压缩文件，必须单独枚举。
- **DSH 是多帧 zstd**（每次 flush 追加一帧），只解第一帧会静默丢内容；`_zstd.py` 用
  `ZSTD_decompressStream` 循环解码。用量在 `assistant/message.data.usage`
  （`inputTokens` 未缓存 / `cacheReadTokens` 命中 / `cacheWriteTokens` / `outputTokens`），
  本工具按 `pin = 三者之和`、`hit = cacheRead` 映射，与 WorkBuddy 侧同口径；模型取
  `message.source.model`，`delegationDepth > 0` 标为子代理。事件流只到消息粒度，
  **不宣称** DSH projection 里的 surface 级 token 归属。
- **ZCode** 的 `message.sequence` / `part.sequence` 实测全为 0，无法按序列切上下文，
  `ctxN` 只能按 `part.time_created` 推进（用 `<=`，才能把同一毫秒完成的工具结果算进去）；
  逐调用必须认 `model_usage`，`turn_usage` 只做交叉校验（实测两者 `sum(input)` 差 0.006%）。
- **零输入调用**（`status=error/cancelled`）保留在调用列表里，但不计入命中率与积分 / 成本
  分母，与 WorkBuddy 侧口径一致。
- **积分只有 WorkBuddy 有**；Codex / ZCode / DSH / Antigravity 按刊例价估算成本
  （`pricing.py`），金额口径照常显示，但**这些平台的页面里不出现任何积分字样**：
  分组标题给 `≈¥x.xx` 小计，工具 / 调用 / 冷启动等列表行里原本写死 `0.00 分` 的
  那一格改成 `≈¥x.xx`（拿不到估算值时留破折号），排序也改按估算成本。
  WorkBuddy 侧仍以真实积分为主口径，混合视图按行各显示各的。

WorkBuddy 侧：


**模型标识**：`providerData.model` 是稳定的底层模型 ID（本机出现过
`deepseek-v4.1-flash`、`hy4-free`、`step-5-preview`、`hy4-preview-f`、`hy3`），
`requestModelName` 是随客户端版本变化的展示名 —— 同一个 `deepseek-v4.1-flash`
在本机就写过 `DeepSeek-V4.1-Flash` / `Deepseek-V4.1-Flash` / `deepseek-v4.1-flash`
三种。早期拿展示名当聚合键会把一个模型拆成三份，构成环看起来像重复计数。
`scan_all()` 现在按输入 token 把每次调用归到归一的 `model`（老数据缺 `model` 时
退回展示名），再全库投票选出得票最多的展示名统一显示；单平台视图「按模型 · 输入 token」
环据此拆分，会话中途换模型也能分别计入，同一模型不会因大小写差异被拆开。
会话列表显示该会话按 token 加权的主模型。`sessions` 表的模型名只作为整段会话
都没有 `providerData` 时的兜底，因此 db 不可读不影响模型环。
口径提示：该环按**输入 token** 归因，不是按积分或调用次数；积分只对扣费模型非零。

**一轮不等于一条真人提问**：`build()` 把每条 `type=message, role=user` 记为一轮，
而客户端会把后台任务通知（`<task-notification>`）、上下文压缩摘要（`<cb_summary>` /
`isCompacted`）与系统提醒也写成 user 消息。`user_kind()` 依据 `providerData` 的
`isCompacted` / `isSummary` / `isMeta` / `startsNewUserRequest` 与正文里的 XML 标签
依次判定五类；`t["q"]` 始终保留原文供 `scope=turns` 全文检索，新增的 `t["disp"]`
只负责列表展示（非真人输入给一句可读摘要，不铺整段 XML）。本机一个 351 次调用的
会话实测 15 轮 = 7 条真人输入 + 6 条后台任务通知 + 1 条压缩摘要 + 1 条纯系统注入。

**子代理是独立会话**：`Explore` 等子代理运行在 `agent-*` 前缀的独立 jsonl 里，行内有
`providerData.isSubAgent` 与 `agent` 标记，token / 积分单独计费，不会并进主会话的统计。
`scan_all()` 给每个会话记 `is_sub` / `agent` / `root` / `first_ts` / `agent_reqs`，
主会话另记 `Agent` 工具调用的时间戳。**记录里没有父会话 id**，但子会话的
`rootRequestId` 等于派发它的那次 `Agent` 调用的 `conversationRequestId`，所以首页的
「主会话 → 子代理」优先用这个键精确匹配；字段缺失（老记录、跨项目根）时才退回
时间戳就近匹配（5 秒窗口）。子会话也可作为父级，嵌套派生挂到最近的一层。
匹配上的父子在首页会话列表里收编成缩进子树，父行标数量、子行标「派生自」；
跨页或匹配不上的子代理不收编，改在行内注明父级 / 未能定位，避免重复或丢失。
本机实测：1 个主会话的 2 次 `Agent` 调用对应 2 个 `Explore` 子会话（相差 16–33 ms），
两者共享同一个 `rootRequestId`。

`rawUsage` 用到 `prompt_tokens`、`prompt_cache_hit_tokens`、`completion_tokens`、`credit`。
`providerData.isCompacted` / `compactType` / `isSummary` 用于识别上下文压缩，
决定每次调用的可见区间起点 `vf`（详见「压缩感知」）。
并行工具调用里只有第一个 `function_call` 带 usage，其余标「并列调用 · 无独立 usage」。
末尾半行（客户端正在写入时）会跳过而不是让整个会话报错。

**可见字数 ≠ 输入 token**：可见字数是 `[vf, ctxN)` 区间内中文/代码等字符数，
真实 `prompt_tokens` 还包含系统提示与工具 schema（不在 jsonl 里）。
`miss == pin − hit` 在全库逐条成立，命中总量本身准确；
统计修正动的只是「哪些块算进这次调用」，从不动 `rawUsage` 的任何数字。

**两个「调用数」口径**：索引页 `/` 显示 `scan_all()` 数到的 `function_call` 条数
（最大会话 1026），会话页与 `/stats` 用完整解析后的调用序列（同一会话 1328）——
多出的是不带独立 usage 的并列调用与最终回答。本文实测章节统一用后者。

**积分单价（本机实测 2026-11-06，单位：积分 / 百万 token）**

每次调用的 `rawUsage.credit` 与「未命中输入 / 缓存命中输入 / 输出」三部分 token 近似线性，
用全库 3953 次 deepseek 调用最小二乘反推（残差 rms ≈ 0.003 积分），只有三档、无中间值：

| 档位 | 未命中输入 | 缓存命中输入 | 输出 | 典型时段（北京时间） |
| --- | ---: | ---: | ---: | --- |
| 谷 1× | 14.29 | 0.286 | 57.14 | 12–14、18–次日 09；周末与部分活动日全天 |
| 峰 2× | 28.57 | 0.571 | 114.29 | 09–12、14–18 |
| 新档 4× | 57.14 | 1.143 | 228.57 | 2026-11-05 15:25 起出现，11-06 的 deepseek 调用全部落在此档 |

三部分比例恒为 50 : 1 : 200，倍率整体作用于三部分，不是某一项单独涨价。
因此**跨日比较单位成本前必须先确认档位相同**：11-06 的 174 次 deepseek 调用全在
15–17 点（历史 2× 峰时段）却是 4×，实付 69.88 积分、按 2× 只需 34.62，多花 102% ——
这是倍率变化，不是用量变大或缓存变差；缓存命中率只改变三部分的结构，不改变各档单价。
`rawUsage.quota`（24 小时重置的用量进度）与 4× 档同时出现，此前 1×/2× 记录没有该字段。

`/stats` 的「积分/万未命中」是 `总积分 ÷ 未命中 token` 的粗算值（本机此刻约 0.58），
它把输出 token 与不同档位混在一起，**不等于上表的真实单价**，只适合看长期趋势。

**可见上下文 ≠ 完整请求。** jsonl 里只有消息和工具结果，不含系统提示与工具 schema，
所以「本次带上 N 字」和「接口报 M token」不能换算，两者都列出来仅供参考。

`/stats` 的「按刊例估算」是跨平台口径：按公开价目把每次调用折算成人民币（fresh 输入 /
缓存命中 / 输出三档），只用于排序与横向对比，**不是账单** —— 订阅套餐、限时折扣、
峰谷分时、长上下文加价都不在内。同一行还给「成本构成」三段占比（`cost_fresh` /
`cost_cache` / `cost_out`，见 `/api/stats`）：命中率 96% 看着很健康，但缓存读便宜
× 量极大时仍可能是主因，只看命中率容易误判。再往下有一行默认折叠的
「未命中 token 归因」：按工具累计未命中输入与估算金额，摘要直接给出最大来源及其占比
（实测 Bash 长期占一半），点开才是逐工具表格；它回答的是「谁在往上下文里灌东西」，
数据来自 `/api/stats` 的 `tools`。WorkBuddy 的真实积分仍看「累计积分」；
未收录的模型走中端估算档，
`pricing.price_src()` 会明确返回 `fallback`，沿用上一代档位的近似值返回 `approx`，
官方刊例价才返回 `list`。最贵调用列表已改为按这个估算值排序，
否则没有积分字段的平台会永远沉底。

价目表 **2026-11-23 逐条核对过**：混元 Hy3 / Hy4、智谱 GLM-5.3 / Flash、DeepSeek V4.1
Flash、Kimi K3.1 Pro、蚂蚁百灵 Ling-3.2-flash、Google Gemini 3.8 Flash、OpenAI GPT-5.6 /
6.2 系列、Anthropic Claude 都取自厂商官方定价页（来源写在 `pricing.RATES` 第四列）；
美元仍按 `6.67` 折算（当日浦发中间价 6.6719 / 南京银行 6.6760，与上次核对的 6.6726
基本一致）。DeepSeek、Kimi 直接采用官方人民币价，不再走「美元 × 汇率」多绕一层。

几个已知时点差异不进计算：Hy4 在 TokenHub 至 2026-12-31 五折；GPT-5.6 Sol 促销至
11-30；Gemini 3.8 Flash 的引导价到 2026-12-31 为止，之后输入 / 输出翻倍到 $1.50 /
$7.50、缓存 $0.075 → $0.15；Ling-3.2-flash 上线前两周免费。GPT-5.6 Terra 与 GPT-6.2
按 ≤272K 短上下文档计，长上下文的倍率不加价。DeepSeek 工作日下午高峰时段三档价格
翻倍，本表固定取空闲时段价，因此那段时间的调用会低估。`codex-auto-review` 是 Codex
自动审查的任务别名，官方按套餐计、不公布按量刊例价，表里沿用中端档并标为 `approx`，
不冒充官方价；本地 Qwen 模型没有 API 价，仍走 `fallback`。

ZCode 的 sqlite 没有 system 角色，`sources/zcode.py` 的 `system_prompts()` 可以从
`~/.zcode/cli/rollout/model-io-*.jsonl` 补出系统提示与工具 schema（本机去重后 4 种、
平均约 8.5K 字、每次 55 个工具）；该快照覆盖不全（170/1287 次调用），只作补充，
不参与逐调用统计，避免与 `model_usage` 重复计数。


### 这个工具能回答什么

以下是在本机样本上跑出来的结论，页面 `/stats` 会实时重算，不用再手写脚本：

1. **输入的大头是缓存，不是新内容。** 全库约 9.89 亿输入 token，98.32% 命中缓存
   （2026-11-06 实测，页面实时重算），真正计费的是剩余部分加输出。
2. **上下文构成里，用户输入只占很小一块。** 工具结果与系统注入占绝对多数，
   想省 token 先管工具输出。
3. **缓存失效是常态。** 全库找出 53 次「前一次 >80% 命中、这次 <50%」的断点
   （压缩点已排除，不算缓存失效），短间隔（1–10 分钟）最常见，
   触发机制无法从本地数据确定。
4. **重启很贵，且单价随时段/档位变。** 重启后第一次调用要重算整段历史，
   成本 ≈ 未命中上下文 token × 当档单价（峰档 28.57 积分 / 百万 token，谷档减半，
   4× 档翻倍，见上文单价表）。实测 33.7 万上下文 → 9.47 分，
   第二次调用就恢复到 0.43 分。


## 7 已知限制

1. **完整模式需要本地起服务**，不能像静态页那样 `file://` 双击打开。
2. **静态模式仍会截断**（150 次调用 / 3000 字），它是离线兜底，不是完整视图。
3. **缓存命中边界是估算**：接口只给命中 token 总数，不给切分位置。按「可见字数 ×
   命中比例」在块边界上切，块级基本准确，跨界那一块内部有误差；两个模式口径一致。
4. **搜索是流式扫描而非倒排索引**：冷缓存首次全库搜索约 2.4 s，加 `--warm` 后不到 0.5 s。
5. **默认只监听 `127.0.0.1` 且无鉴权**。绑定非本机地址时强制要求 `--token`；
   `POST /shutdown` 校验 Host / Origin / Sec-Fetch-Site 与令牌：Host 为 loopback 时
   与默认部署一致，Host 非 loopback（`--host 0.0.0.0`）时以合法令牌为准，否则
   `/shutdown` 与 `/download` 在远程访问下会恒 403。
   它是唯一的写操作端点（只让进程退出，不动磁盘）。
6. **`start.sh stop` 的 `pkill` 兜底**在 PID namespace 隔离的环境（如 WorkBuddy 的
   exec 沙箱）里看不到桌面进程，但优先走的 HTTP `/shutdown` 不受影响。
7. **积分来自本地记录**，云端补扣或赠送的部分不在里面。
8. **Windows 版已在真机试用，但覆盖面仍有限**：2026-11-07 在 Windows 上确认
   索引与会话概览可用，并据此修掉一处跨平台 bug —— 调用详情把毫秒时间戳直接
   传给 `time.localtime()`，Linux 静默显示 58375 年、Windows CRT 抛
   `OSError(Errno 22)` 导致 500；现统一走 `fmt_ts()` 做量纲归一与越界保护。
   `windows/` 三件套与自包含 `TokenTrace.bat` 仍只做了静态检查 + Linux Python
   模拟；真机仍需确认四点：`projects\` 的实际层级深度、中文或空格用户名下
   WAL 模式 `workbuddy.db` 的只读打开、控制台隐藏效果、含中文路径时的传参。
9. `~/.workbuddy/projects/*.jsonl` 会随新对话增长，但那是 WorkBuddy 写的，本工具只读。
10. **块检索结果按关键词缓存 60 秒**（最多 8 个词），期间新写入的会话不出现在旧结果里；
    点「强制重检」或加 `refresh=1`。单块命中位置封顶 500 处，列表页每块最多列 8 个片链接，
    单片最多高亮 200 处 —— 都是为守住单页体积，全文仍可通过 API 完整取回。
11. **压缩起点依赖 `providerData.isCompacted` 标记**：只在本机 WorkBuddy 的
    `<cb_summary>` / `<conversation_history_summary>` 消息上验证过。若客户端换了字段或
    采用别的压缩形态，`vf` 会保持 0 而退回旧口径（不会报错，但统计会再次失真）；
    此时 `/s/<sid>/compact` 会显示「未发生压缩」，可据此发现。
12. **压缩事件页只比方向不比幅度**：可见字数是字符数、真实输入是 token，
    系统提示与工具 schema 也不在可见块里，两者不能换算。
13. **检查更新可下载校验，但不自动安装**：浮窗的「下载到本地」会下载资产并比对 SHA256 后存到
    `~/Downloads/token-trace-updates/`，但不会执行 `sudo dpkg -i`，也不会覆盖正在运行的 `.bat`。
    Linux 装包要 root、Windows 要替换运行中的文件，自动执行等于开一条远程代码执行路径，
    所以安装始终由用户手动完成一步。访问不了 GitHub 可用 `TRACE_MIRROR` 指向前缀式镜像，
    校验逻辑不变。
14. **空闲自动停止默认 10 小时**：无任何页面请求后进程自己退出，释放缓存内存；页脚「停止服务」
    可立即关闭。桌面启动脚本不会自动拉起，需要时从应用菜单或终端重新启动。`--idle-timeout 0`
    或 `TRACE_IDLE_TIMEOUT=0` 可关闭自动停止。
15. **更新检查依赖 `api.github.com`**：受限网络下查不到就静默失败，页面上不出现任何提示，
    既不影响任何页面加载，也不会反复重试；默认关闭，要彻底禁用就用 `--no-update-check`。
    另外压缩后的第一次调用常有 `pin=0`（并列调用，无独立 usage），
    校验表会自动取之后第一个带 usage 的调用，所以「压缩后调用号」可能不紧邻压缩点。
16. **按模型拆分只做到首页画像这一层**：首页环按归一的 `providerData.model`
    对输入 token 分模型统计，会话列表只显示该会话的加权主模型；会话内 KPI、趋势与积分仍是
    全模型合计，不提供按模型筛选会话或按模型拆分计费（见「数据来源与口径」）。
17. **积分单价分 1× / 2× / 4× 三档**，且时段与策略会变；跨日比较单位成本前须先
    归一到同一档，`/stats` 的粗算单价不能当真实单价用（见「数据来源与口径」）。
18. **`.bat` 无法内嵌图标或做 Authenticode 签名**：批处理是纯文本，Windows 的图标
    与签名机制都针对 PE 文件。图标由 `TokenTrace.bat shortcut` 释放内嵌 ico 后
    写进快捷方式实现；发布完整性用 `SHA256SUMS` 核对。要原生图标与签名需另出
    `.exe` / `.msix` 载体并购买 OV / EV 代码签名证书；`windows/sign-release.ps1`
    只是给维护者用自有证书签 `.ps1` 的可选入口，仓库不附带证书。
19. **视觉参照 dsh-context，但数据面比它窄**。这里借鉴的是 DeepSeek Harness 插件
    `dsh-context` 的视觉语言（设计令牌、深浅色、treemap、热力图、堆叠构成、
    按数据密度降级），不是它的数据能力。WorkBuddy 的 jsonl 只有上下文块序列、
    逐调用 `rawUsage`、压缩标记与工具摘要；**没有**逐消息官方 token 归因、
    工具 schema 体积、stream chunk 时间戳、`surfaceOp` 上下文替换事件、子委派
    （fleet）关系与官方 `ContextBreakdown`。因此本工具：
    - 用**原文字符数**近似块体积，估算值统一标 `≈`，不冒充 token；
    - 用 `_derive()` 的前缀和与 `vf` 重建「本次可见区间」，但不重放任意历史时刻
      的完整上下文快照（treemap 是归档全文口径，不等于某次请求带上的内容）；
    - 不提供 TTFT / 耗时分段、交互式子代理关系图、跨组件 hover 联动与拖拽钻取 ——
      前者缺数据，后者需要客户端状态机。零脚本约束下改用 `<a href>` 直达块全文 /
      调用详情、SVG `<title>` 原生提示、`?k=` 类别聚焦作为等价降级。
20. **过渡动画依赖浏览器能力，且零脚本下不做数字插值**。跨文档视图过渡需
    Chrome / Edge 126+（或支持 `@view-transition` 的同类内核），`::details-content`
    高度渐变需 131+；不支持时浏览器直接忽略这些规则，页面照常跳转、`<details>`
    照常展开，功能不丢。KPI 数字区用的是跨页局部淡入与整条数字带的位移淡入，
    **不是**从旧值滚动到新值的 count-up —— 后者需要 JS，或把带千分位的数字
    改写成 CSS counter，会破坏可复制文本与 `≈` / 单位标注。系统的
    `prefers-reduced-motion` 会一并关掉所有动效，打印时隐藏悬浮返回胶囊。
21. **零脚本下折叠内容仍占 HTML 字节**：`<details>` 收起的部分依然在响应里，
    「按调用浏览」每页 40 行折叠摘要约 +8 KB；逐块清单放在调用详情页（那里同样折叠），
    不在此重复铺开。单轮详情 `/s/<sid>/t/<n>` 已补分页，避免一轮几百次调用把单页
    撑过 96 KB 硬闸（长会话实测修复前 89.4 KB、修复后回到 56 KB 量级）；首页会话
    列表同样按 32 条/页分页，单页体积与会话总数无关（放大索引 400 个会话仍 46.8 KB）。
    页脚「本页 HTML x KB」按**整页响应字节**计算（含内联 CSS 与 header），与 96 KB
    硬闸同口径。
    单平台视图「按模型」环按归一的 `providerData.model` 分组、展示名取全库得票最多的
    写法，与 `workbuddy.db` 是否可读无关；只有整库都没有模型名时才显示空态，
    不画「未知模型 100%」的单色环。
22. **轮来源分类依赖客户端写入的字段**：判定用的是 `providerData.isCompacted` /
    `isMeta` / `startsNewUserRequest` 与 `<task-notification>` / `<cb_summary>` 标签。
    若客户端改了这些字段名或通知格式，未被识别的消息会落到「内部消息」或「用户消息」，
    不会丢轮、也不会影响调用与 token 统计；此时需同步 `gen_trace.user_kind()`。
    分类是**基于写入侧标记的推断**，不是客户端提供的官方「消息来源」枚举。
23. **子代理与父会话的关联优先精确、其次推断**：jsonl 没有写父会话 id，但子会话的
    `rootRequestId` 与派发它的 `Agent` 调用的 `conversationRequestId` 是同一个值，
    会话列表的子代理标签优先按这个键匹配；键缺失时退回「`Agent` 调用时间 ↔ 子会话
    首条时间」的 5 秒窗口，此时同一时刻并行派生多个子代理、或日志时间戳缺失仍可能
    匹配不准。匹配不上的子代理仍留在列表里，行内标注「未能定位父级」。子代理会话本身、
    token 与调用统计是**事实**，只有归属在兜底路径下才是推断。
    另外子代理的 token / 积分在独立会话里统计，不会自动汇总到主会话。
24. **同机互链依赖监视器的 Web 模式**：`workbuddy-token-monitor` 的 Qt 桌面窗口是进程内聚合，不开 HTTP 服务，因此只有 `--web` 模式（默认 8791）才会被探测到；Windows 侧监视器本就只有 web 形态，链路天然可用。探测只连本机、150 ms 超时，**不会**因此访问外网。
25. **缓存容量自适应有上限**：默认 `cap = max(32, 会话数 + 8)`，最多 256 个会话（约 380 MB RSS）。
    低内存容器可用 `--cache` 显式压低，代价是遍历全部会话的路径会重复解析。
26. **会话全文缓存不是实时增量**：`scan_all()` 按 `(mtime, size)` 增量重扫索引，所以
    `/api/sessions` 能看到刚追加的调用；但宽表 / 调用明细走的是 `STORE.get()` 首次解析的
    会话全文快照，不会自动更新。取数前在宽表加 `refresh=1`（会清掉全文缓存、重扫索引，
    并在 `meta` 返回 `indexed_at` / `source_mtime_max` / `data_as_of` / `refreshed`），
    或重启服务。另注意两端点口径不同：`/api/sessions` 只数有 `prompt_tokens` 的
    `function_call`，宽表还包含「最终回答」与无独立 usage 的调用（见 `docs/API.md` §7）。
    超过 256 个会话时超出部分仍走 LRU，`/stats` 每次请求会重新解析它们（单次约
    0.1–0.7 s/会话，线性而非二次退化）；此时可用 `--cache` 显式调大，代价是内存
    （单会话约 1.5 MB）。这是「内存上限」与「全库统计速度」之间的取舍，不是缺陷。
27. **块级 token 是估算，不是官方 tokenizer**：块全文页、块清单悬停提示与「成本最高的块」
    里的 `≈ N token` 由 `gen_trace.est_tokens()` 给出 —— CJK 每字记 1 token、其余字符
    每 4 个字符记 1 token，解析期算一次存进块对象。它只用于展示与排序，**不能当账单**：
    真实计费还受系统提示、工具 schema、BPE 切分与缓存命中影响。「成本最高的块」=
    估算 token × 被携带次数，衡量**重复携带的累计量**而非某次请求的真实输入量；
    `/api/stats` 的 `costly_blocks` 是同一口径。块的时间戳取该块写入上下文那行 jsonl 的
    `timestamp`，与调用时间不是一回事；块全文页与 `/rank` 的「写入时间」列直接展示它。

---

## License

MIT
