# Token Trace · 跨 Agent 会话接续

[English](README.en.md)　[快速开始](#快速开始)　[功能](#功能)　[Agent 接入](#agent-接入)　[文档](#文档)　[下载正式版](https://github.com/The-garden-of-sinner/token-trace/releases/latest)

**换个 Agent 接手一个仓库，Git 能告诉你改了什么。上次究竟跑了哪条命令？返回了什么？**

Token Trace（`tt`）把本机编程会话里的用户要求、工具调用和执行结果按块号关联。接手方可以只读那次补丁、那段测试输出，或上下文压缩前的原话。

## 一分钟体验

WorkBuddy 修了订单服务的并发问题。Codex 接手时，本地测试输出显示通过，CI 日志里却还有同名失败。

![虚构订单服务的工具轨迹。并发测试失败，修改 lru.go 后本地通过，CI 运行 18427 所测提交仍待核实。](docs/demo-trace.svg)

**#62 → #63** 是本地测试命令和返回。**#72 → #73** 是读取 CI 日志的命令和返回。要判断修复是否通过 CI，还要对照 #79 → #80 的本地提交，核实那次运行的 SHA。

[下载中文练习](docs/demo-handoff.html) · [English exercise](docs/demo-handoff.en.html)　打开文件页后点右上角的[下载按钮](https://docs.github.com/en/repositories/working-with-files/using-files/downloading-files-from-github#downloading-a-single-file)，用浏览器打开。约 12 KB，只含虚构记录，可离线展开原文。

已有 uv 和 Git 时，在任意目录运行下面这条命令。首次需要联网获取正式版源码，演示本身不读取你的会话。

```bash
uvx --from git+https://github.com/The-garden-of-sinner/token-trace@v2.3.0 tt demo --handoff
```

## 快速开始

需要 Python 3.8+，没有第三方 Python 依赖。网页不需要 JavaScript。

| 使用环境 | 入口 |
| --- | --- |
| Windows | 双击 [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat)，安装后新开终端 |
| Debian / Ubuntu 等 | 安装 [deb 包](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb)，运行 `token-trace` |
| 已克隆仓库 | 离线试用 `python3 -B core/cli.py demo --handoff`。源码下把下文的 `tt` 换成 `python3 -B core/cli.py`，Windows 用 `py -3 -B core/cli.py` |

在**做过开发的项目目录**运行 `tt handoff --here`。只有一个匹配时直接展示交接单。出现候选时，核对平台、时间和最后操作，用完整会话 ID 替换 `SID`。

```bash
tt handoff SID                   # 已完成、曾失败、待验证
tt actions --sid SID --file lru.go
tt commands --sid SID --q "go test"
tt around SID 62 --before 1 --after 2
tt block SID 63
```

块号和文件名取自上图，实际查询用自己交接单里的编号。**v2.3.0 正式版**已有交接和工具查询。`main` 的 **v2.3.1 开发版**另有英文交接、`wait`、`relay` 和网页练习。升级与启动方式见[安装与启动](#安装与启动)。

## 功能

### 从一句回复查到执行过程

| 想核实什么 | 先查哪里 | 还要看什么 |
| --- | --- | --- |
| 当时要求做什么 | `tt brief SID` | `tt search "singleflight" --sid SID --kind user`，按原始块排除摘要 |
| 文件真的改了吗 | `tt actions --sid SID` | 分开看修改请求、写入回执和 diff。再核对当前工作树 |
| 测试最终退出了吗 | `tt commands --sid SID --json` | 追到 `result_idx`。异步任务有 `execution.steps` 时，沿轮询找到最终退出码 |
| 失败后有没有重跑 | `tt handoff SID --json` | `failed[].retry_refs` 指向后续通过的同一命令，原失败仍保留 |
| 对方本轮结束了吗 | `tt wait SID --reply --json` | `completed` 只确认轮次结束。检查结果仍要回到工具记录 |

**缺少回执就保留待验证。** 工具返回了日志，不等于日志里的命令在本轮执行过。[证据字段](docs/API.md#按证据交接) · [15 个固定任务的复测结果](docs/BENCHMARKS.md#交接时能否直接找到关键证据)

### 哪段输出反复占用上下文

`tt waste --here --priority` 找到值得先看的工具返回。`tt compare --here --days 7` 对照前后两周的输入、缓存未命中与重试次数。

<details>
<summary>展开日志样本和会话索引截图</summary>

![虚构样本中，第 3 块日志在 16 次有输入用量的调用中累计约 55,040 token·次](docs/demo-carry.svg)

一次读入的日志在后续调用中可能被反复携带。这里衡量的是估算规模，实际费用还受缓存与模型定价影响。

![按平台、工作区和日期查看会话与用量](docs/demo.png)

首页默认按调用日统计，起止同一天可与月历对账。与公开 API 比较时，选择「仅公开」。[日期口径](docs/DATA.md#首页范围与对账)

</details>

## Agent 接入

| 场景 | 选什么 |
| --- | --- |
| WorkBuddy 能执行终端命令，需要查原始工具输出 | 直接用 `tt` CLI。可装 Skill，教 Agent 如何选会话、核对证据和接力 |
| 宿主支持 MCP，只想给它一个会话的摘要 | `tt mcp --sid SID` 通过 stdio 提供 `tt_handoff` 和 `tt_priority`。可选 `--with-wait` 提供状态短等，不提供原文或发送能力 |
| 需要让 Codex 开始下一轮 | 由已获授权的宿主通过 Codex 自己的入口投递。`tt wait` 观察轮次，`tt relay` 核对回执，两者都不发送消息 |

[CLI、MCP 与原生调用的分工](docs/INTEGRATIONS.md) · [WorkBuddy 与 Codex 的实际接力](docs/RELAY.md) · [等待与续等](docs/USAGE.md#等待一轮工作结束)

### 安装技能

把 [SKILL.md](skills/token-trace/SKILL.md) 放进对应 Agent 的技能目录，或从本机服务的 `/skill` 下载。[安装示例](docs/USAGE.md#agent-接入skill)

> 用 tt 接手这个项目。核对上次修改的文件、实际运行的命令、结果和重试。先列出缺少证据的地方，附块号。

> 用 tt 分析一下哪些插件反复进入上下文。把观察到的调用和积分消耗分开列出。

## 架构

五个适配器把会话解析为上下文块和模型调用。网页、CLI 和 MCP 复用同一套本机查询。[架构图](docs/architecture.svg) · [实现说明](docs/ARCHITECTURE.md)

## 数据源

| 平台 | 默认目录 | 可以追到的记录 |
| --- | --- | --- |
| WorkBuddy | `~/.workbuddy/projects/`、`workbuddy.db` | 工具、上下文、压缩和实际积分 |
| Codex | `~/.codex/sessions/`、`archived_sessions/` | 工具、原生轮次、恢复与压缩 |
| ZCode | `~/.zcode/cli/` | 工具、逐调用用量 |
| DeepSeek Harness | `~/.dsh/sessions/` | 消息、轮次、用量 |
| Antigravity | `~/.gemini/antigravity/` | 可用的调用、工具和用量记录 |

### 设计约束

源数据只读，磁盘索引默认关闭。压缩文件需要可用的 zstd 解码器。[读取位置与覆盖范围](docs/DATA.md)

默认监听 `127.0.0.1:8765`。启用[隐私模式](docs/USAGE.md#隐私模式)的会话不会出现在 Agent 查询中。交给模型的内容可能被宿主发送给模型提供商。发布截图或导出页前检查其中的原文、文件名和路径。

## 安装与启动

<a id="linux"></a><a id="windows"></a>

[Linux](docs/INSTALL.md#linux) · [Windows](docs/INSTALL.md#windows) · [uv / pipx](docs/USAGE.md#本地安装命令行工具) · [升级与校验](docs/INSTALL.md#核对附件)

## 命令行

### 用 tt 查会话

`tt sessions --here` 查本项目，`tt tree SID` 查看子代理，`tt timeline SID --after-idx 62` 只取指定块之后的消息。[命令速查](docs/USAGE.md#查询自己的会话)

### 直接运行 Python

`python3 -B trace_server.py` 在前台启动服务。[端口、缓存与导出参数](docs/INSTALL.md#直接运行-python)

## 双模式

日常用本机服务检索全文。`gen_trace.py` 可生成有截断的静态会话页，可能包含原始对话。公开试用请取上方虚构样本。[两种模式的区别](docs/INSTALL.md#双模式)

## 文档

[使用手册](docs/USAGE.md) · [功能索引](docs/FEATURES.md) · [JSON API](docs/API.md) · [已知限制](docs/LIMITS.md) · [维护与测试](docs/MAINTENANCE.md) · [版本记录](docs/RELEASE.md)

[反馈试用问题](https://github.com/The-garden-of-sinner/token-trace/issues/new?template=first-use.yml)时只描述复现条件，请勿上传真实会话、日志或截图。

## License

[MITNC-1.0](LICENSE) · Source-available，含针对 Anthropic 及相关方的限制。使用条件以许可证原文为准。
