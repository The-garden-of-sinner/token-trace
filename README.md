# Token Trace

<a id="token-trace--跨-agent-会话接续"></a>

[English](README.en.md) · [安装](#安装与启动) · [命令速查](docs/USAGE.md#命令速查) · [Agent 接入](#agent-接入) · [架构](#架构) · [版本记录](docs/RELEASE.md)

Token Trace（`tt`）用来检索本机的 AI 编程会话。换一个 Agent 接手项目时，可以查到上次改了哪些文件、运行了什么命令，以及工具实际返回了什么。上下文压缩前的记录也能按原文检索。

支持 WorkBuddy、Codex、ZCode、DeepSeek Harness 和 Antigravity。只读本机记录，默认在内存中建立索引。用 Python 3.8+ 即可运行，无需安装第三方 Python 包或构建前端。

## 快速开始

[安装 tt](#安装与启动) 后，在上次工作的项目目录运行下面的命令。

```bash
tt handoff --here
```

匹配到一个会话时，`tt` 直接列出**已完成、曾失败、待验证**三类记录。如果同一目录有多个会话，先按平台、时间和最后一次操作选出会话 ID，再运行 `tt handoff SID`。

下面是一段虚构的交接记录。WorkBuddy 改了订单服务的缓存代码，Codex 接手后要核实测试结果。每行的两个编号分别指向工具请求和返回。

![WorkBuddy 到 Codex 的交接记录。并发测试失败，修改 lru.go 后本地测试通过，CI 日志里仍有同名失败。](docs/demo-trace.svg)

`#62 → #63` 是本地测试，输出显示通过。`#72 → #73` 读到的 CI 日志里还有同名失败。下一步可以对照 `#79 → #80` 的本地提交列表，查清 CI 运行 18427 测的是哪个版本，再决定是否重跑。

<a id="功能"></a><a id="命令行"></a><a id="用-tt-查会话"></a><a id="从一句回复查到执行过程"></a>

## 回查工具执行过程

交接单的块号可以直接用来读原文。以下沿用图中的文件名和编号。查询自己的项目时，把 `SID` 换成完整会话 ID，块号换成该会话中的编号。

```bash
tt actions --sid SID --file lru.go         # 找到修改请求和对应的 diff
tt commands --sid SID --q "go test"        # 找出前后两次测试
tt around SID 62 --before 0 --after 1      # 一起读命令和紧随其后的输出
tt block SID 73                            # 单独读 CI 日志
```

**如果命令在后台运行**，第一次返回可能只有进程编号。用 `tt commands --sid SID --json` 查看 `execution.steps`，沿后续轮询查最终输出和退出码。缺少结果时，保留待验证状态。[异步执行的判定规则](docs/API.md#codex-异步执行)

**如果上下文已经压缩**，交接单会标出能定位到的用户请求。上例中，`#53` 要求合并并发请求并修复竞态，`#61` 又要求补单测和跑全量测试。只看最后一次测试输出，会漏掉对单测的要求。[查找原始请求](docs/USAGE.md#压缩后找回用户要求和验证命令)

## 在网页里看同一段会话

打开 `http://127.0.0.1:8765/`，按工作区找到会话。在「工作交接」里点块号，可以直接读原文。要查一次模型调用带上了哪些工具输出，回到「会话概览」按调用展开。

![订单服务的会话概览。23 次调用、82 个上下文块，图中展示各类内容占比和压缩前后的上下文规模。](docs/demo-session.png)

<details>
<summary>展开会话索引、工作交接和全局统计截图</summary>

同一份虚构项目的记录分散在五个编程助手里。首页把它们按工作区归在一起。

![五个平台的会话按工作区汇总，可按日期、平台筛选或搜索原文。](docs/demo.png)

交接单保留原始块号。右边的文本可手动复制给接手方，复制前请检查文件名和会话 ID。

![工作交接页显示已完成、曾失败和待验证项，点击编号可回查。](docs/demo-work-handoff.png)

全局统计按会话修改日筛选，首页默认按调用日切分跨日用量。比较两个页面时请先[对齐日期和可见范围](docs/DATA.md#首页范围与对账)。

![全局统计中的会话用量、活动日历与上下文构成。](docs/demo-stats.png)

</details>

<a id="哪段输出反复占用上下文"></a>

## 分析上下文开销

在这段订单服务会话里，工具返回占归档文本的 **83.5%**，按字符数计算。要知道哪段日志反复进入后续调用，可以按块查看累计携带量。

```bash
tt waste --here --priority    # 定位反复携带的大段输出
tt compare --here --days 7    # 对照最近七天与前七天的输入量、缓存未命中和重试
```

<details>
<summary>一段日志在 16 次调用中占用了多少上下文</summary>

![第 3 块日志约 3,440 token，在 16 次有输入用量的调用中累计约 55,040 token·次](docs/demo-carry.svg)

这是按原文长度和可见调用估算的累计携带量。实际费用还取决于缓存命中和模型价格。WorkBuddy 记录的积分消耗单独统计。[用量口径](docs/DATA.md)

</details>

<a id="安装技能"></a>

## Agent 接入

能执行终端命令的 Agent 可以直接使用 `tt`。安装 [SKILL.md](skills/token-trace/SKILL.md) 后，可以用一句话指定查询范围和预期结果。

> 用 tt 找到 WorkBuddy 上次修改缓存的会话，核对测试命令、输出和后续重试。列出还没验证的事项，附上块号。先不要改代码。

如果宿主只需要一个会话的摘要，用 `tt mcp --sid SID` 将 MCP 工具限定在该会话。它提供交接单和开销线索，不能浏览其他会话或读取任意原文。[CLI、Skill 和 MCP 的分工](docs/INTEGRATIONS.md)

另一个 Agent 仍在运行时，开发版的 `tt wait SID --reply --json` 可以等待本轮结束。`completed` 表示这一轮结束，测试是否成功仍要查执行记录。发送下一条消息由获授权的宿主负责。[WorkBuddy 与 Codex 协作实例](docs/RELAY.md)

## 安装与启动

<a id="linux"></a><a id="windows"></a><a id="直接运行-python"></a>

| 环境 | 安装或运行 |
| --- | --- |
| Windows | 双击 [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat)，安装后新开终端 |
| Debian / Ubuntu 等 | 安装 [token-trace_all.deb](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb)，运行 `token-trace` |
| 从源码打开网页 | 在仓库根目录运行 `python3 -B trace_server.py`。Windows 可用 `py -3 -B trace_server.py` |
| 从源码安装 CLI | 在仓库根目录执行 `uv tool install --offline .` 或 `pipx install .`，再切换到要查询的项目目录 |

常规查询会复用本机服务，服务未运行时按需启动。升级后用新版启动器打开一次应用。[启动参数与升级](docs/INSTALL.md)

正式版 **v2.3.0** 已支持交接、工具查询和只读 MCP。`main` 上的 **v2.3.1 开发版** 增加了英文交接、`wait` 和 `relay`。安装包以 [GitHub Releases](https://github.com/The-garden-of-sinner/token-trace/releases) 为准。

<a id="设计约束"></a>

## 架构

五个平台的文件格式不同，`tt` 把它们解析成两类记录。**上下文块**保存请求、回复和工具输出，**调用**记录模型当时能看到的块和用量。由此既能从一次调用找回原文，也能从一段日志反查哪些调用带过它。

![五个只读数据源经过统一解析、索引和计算，输出分页 HTML 或只读 JSON。](docs/architecture.svg)

检索和聚合在本机服务里完成，长日志分片读取。浏览器用链接翻页、用原生 `details` 展开内容，**不需要 JavaScript**。

以截图里的项目为例，「工作交接」页的 HTML 为 **16.3 KiB**，另有 49.5 KiB 可缓存的样式。点块号时才取相应的原文。[测量方法与结果](docs/BENCHMARKS.md#readme-示例的页面体积) · [架构详解](docs/ARCHITECTURE.md)

<a id="双模式"></a>

## 数据源

磁盘索引默认关闭，需要跨重启保留索引时才启用 `--cache-db`。部分压缩记录需要 zstd 解码器。平台没有保存的工具返回，`tt` 无法补全。[各平台的记录位置与限制](docs/DATA.md#默认读取位置)

开启[隐私模式](docs/USAGE.md#隐私模式)的会话不会出现在 Agent 查询里。宿主可能把查到的原文发给模型提供商。真实会话的 [HTML 导出或静态归档](docs/INSTALL.md#双模式)也可能包含对话、路径和命令。

## 文档

[使用手册](docs/USAGE.md) · [安装 Skill 与 `/skill` 下载](docs/USAGE.md#agent-接入skill) · [JSON API](docs/API.md) · [架构](docs/ARCHITECTURE.md) · [验证方法与结果](docs/BENCHMARKS.md) · [已知限制](docs/LIMITS.md) · [反馈问题](https://github.com/The-garden-of-sinner/token-trace/issues/new?template=first-use.yml)

<a id="一分钟体验"></a>

<details>
<summary>没有本地会话时，如何复查开头的测试和 CI 日志？</summary>

[订单服务示例](docs/demo-handoff.html)收录了图里的原始请求、代码差异和测试输出。在 GitHub 文件页下载 HTML，用浏览器离线打开，展开 `#63` 和 `#73` 就能对照。示例只含虚构记录。

在本仓库的源码目录也可以直接查看。Windows 将 `python3` 换成 `py -3`。

```bash
python3 -B core/cli.py demo --handoff
python3 -B core/cli.py demo --block 63
python3 -B core/cli.py demo --block 73
```

[其他运行方式与示例说明](docs/USAGE.md#不读取本机历史的离线演示)

</details>

## License

[MITNC-1.0](LICENSE) · Source-available，含针对 Anthropic 及相关方的限制。使用条件以许可证原文为准。
