# Token Trace

<a id="token-trace--跨-agent-会话接续"></a>

[English](README.en.md) · [安装](#安装与启动) · [使用手册](docs/USAGE.md) · [命令速查](docs/USAGE.md#命令速查) · [文档目录](docs/README.md)

Token Trace（`tt`）把不同编程助手留在本机的会话按项目整理到一起。在浏览器里搜索一行报错，可以找到当时执行的命令、原始输出和前后的代码改动。每次模型调用的上下文和 Token 用量也能逐条查看。

支持 WorkBuddy、Codex、ZCode、DeepSeek Harness 和 Antigravity。基于 Python 3.8+ 标准库，无需安装第三方 Python 包或构建前端。

<a id="在网页里看同一段会话"></a>

![订单服务的会话概览，包含 23 次模型调用、82 个上下文块和一次压缩](docs/figure/demo-session.png)

图中的订单服务会话来自虚构样本。曲线下降处对应一次上下文压缩，被替换的 29,640 个字符仍可检索。

<details>
<summary>会话索引、工作交接与全局统计截图</summary>

![按工作区、平台和日期浏览本机会话](docs/figure/demo.png)

![交接单按状态列出操作，点击块号可核对原文](docs/figure/demo-work-handoff.png)

![全局统计中的用量和费用构成](docs/figure/demo-stats.png)

</details>

<a id="快速开始"></a><a id="linux"></a><a id="windows"></a><a id="直接运行-python"></a>

## 安装与启动

| 环境 | 启动方式 |
| --- | --- |
| Windows | 双击 [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat)，安装后新开终端即可使用 `tt` |
| Debian / Ubuntu | 安装 [token-trace_all.deb](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb)，运行 `token-trace` |
| 源码 | 在仓库根目录运行 `python3 -B trace_server.py`，打开 [127.0.0.1:8765](http://127.0.0.1:8765/)。Windows 将 `python3` 换成 `py -3` |

首页按工作区列出会话。点进会话可以按轮次浏览，或在搜索框输入文件名、命令和报错片段。[安装命令行与升级](docs/INSTALL.md) · [数据目录](docs/reference/data.md#默认读取位置)

<a id="功能"></a><a id="命令行"></a><a id="用-tt-查会话"></a><a id="从一句回复查到执行过程"></a><a id="回查工具执行过程"></a>

## 工具调用与测试结果

订单服务的 `TestBatchGetConcurrent` 在本地复测通过，CI 日志中仍有同名失败记录。按测试名检索后，可以沿时间线核对补丁和复测结果。图中每对编号分别指向工具请求和返回。

![首次并发测试失败，修改 lru.go 后本地测试通过，读取 CI 日志时发现同名失败](docs/figure/demo-trace.svg)

`#62 → #63` 能确认修改后的本地测试通过。`#72 → #73` 记录了 CI 运行 18427 的失败日志。判断两次测试是否覆盖同一份代码，还需要对照 CI 的提交号和 `#79 → #80` 的本地提交列表。

在终端中，先用 `tt sessions --here` 列出当前项目的会话。以下沿用图中的文件名和编号，查询自己的记录时换成实际会话 ID 和块号。

```bash
tt actions --sid SID --file lru.go       # 文件操作与对应的差异
tt commands --sid SID --q "go test"      # 测试命令与返回
tt around SID 62 --before 0 --after 1    # 请求及紧邻的结果
tt block SID 73                          # CI 日志原文
```

后台任务的首次返回可能只有进程编号。若记录完整，可沿[轮询记录](docs/api-detail/sessions.md#工具执行)核对最终输出和退出码。

<a id="agent-接入"></a><a id="安装技能"></a>

## 跨 Agent 接续

从 WorkBuddy 转到 Codex 排查 CI 时，可在项目目录查询上次修改的记录。

```bash
tt handoff --here
```

匹配到多个会话时，按来源、时间和最近操作选择，再运行 `tt handoff SID`。交接单分为**已完成、曾失败、待验证**三类，附上原文块号。上例中，压缩前的 `#53` 要求修复竞态，压缩后的 `#61` 又要求补单测。

需要 Agent 自行查询时，可加载 [SKILL.md](skills/token-trace/SKILL.md)，也可从本机 `/skill` 下载。只开放单个会话的摘要和开销线索时，可用[只读 MCP](docs/guide/integrations.md#只读-mcp)。

<a id="哪段输出反复占用上下文"></a><a id="分析上下文开销"></a>

## 上下文与用量

按字符数计算，示例中的工具返回占归档文本的 **83.5%**。要追踪一段日志在后续请求中的开销，可以从原文块反查携带过它的调用。

```bash
tt waste --here --priority    # 按累计携带量定位大段输出和重复读取
tt compare --here --days 7    # 对照最近两周的输入量、缓存未命中和重试
```

<details>
<summary>工具返回的累计携带量与脱敏分享图</summary>

![同一段日志约 3,440 token，被 16 次有输入用量的调用携带](docs/figure/demo-carry.svg)

累计携带量由块的估算 token 数乘携带次数得到。实际费用还取决于模型价格和缓存命中情况。[统计口径](docs/reference/data.md) · [用量分析 API](docs/api-detail/analytics.md)

</details>

<a id="设计约束"></a><a id="双模式"></a><a id="数据源"></a>

## 架构

`tt` 只读本机会话，默认在内存中建立索引。**上下文块**保存消息和工具记录，**调用**关联当次可见的块与用量。服务端按需生成 HTML 和 JSON。网页无需 JavaScript，长日志按分片加载。

![五个来源经统一解析和索引，供本机网页、命令行及只读 API 查询](docs/figure/architecture.svg)

[架构详解](docs/reference/architecture.md) · [页面体积实测](docs/reference/benchmarks.md#readme-示例的页面体积) · [配置与隐私](docs/guide/config.md)

磁盘索引默认关闭。部分压缩记录需要 zstd。隐私会话从公开查询中排除，首页默认保留汇总用量。真实会话导出的 HTML 可能含原文，向 Agent 提供记录前请确认宿主的转发范围。

## 文档

[文档目录](docs/README.md) · [JSON API](docs/API.md) · [已知限制](docs/reference/limits.md) · [版本记录](docs/RELEASE.md#版本与更新)

[正式版 v2.3.0](https://github.com/The-garden-of-sinner/token-trace/releases/tag/v2.3.0) 支持以上会话查询与交接。`main` 上的 **v2.3.1 开发版**另含 [`tt wait`](docs/USAGE.md#轮次等待)、[`tt relay`](docs/guide/relay.md) 和英文交接单。

<a id="一分钟体验"></a>

<details>
<summary>离线示例 · 订单服务的测试与 CI 日志</summary>

下载[单文件 HTML](docs/demo/demo-handoff.html) 后用浏览器打开，展开 `#63` 和 `#73` 对照结果。也可以在源码目录运行以下命令。示例使用虚构数据，不读取本机会话。

```bash
python3 -B core/cli.py demo --handoff
python3 -B core/cli.py demo --block 63
python3 -B core/cli.py demo --block 73
```

[其他运行方式](docs/USAGE.md#离线演示)

</details>

## License

[MITNC-1.0](LICENSE) · Source-available，含针对 Anthropic 及相关方的限制。使用条件以许可证原文为准。
