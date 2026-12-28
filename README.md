# Token Trace

<a id="token-trace--跨-agent-会话接续"></a>

[English](README.en.md) · [下载 v2.3.1](https://github.com/The-garden-of-sinner/token-trace/releases/tag/v2.3.1) · [快速开始](#快速开始) · [跨 Agent 接续](#跨-agent-接续) · [典型场景](#典型场景与提示词) · [文档](docs/README.md)

**Token Trace（`tt`）是跨会话、跨平台的本地 AI Agent 上下文传递器与详情索引。** 按项目检索对话、工具调用和原始输出，接续开发任务，分析 Token 开销。

支持 WorkBuddy、Codex、ZCode、DeepSeek Harness 和 Antigravity。只读本机记录，默认使用内存索引。零第三方 Python 依赖，零 JavaScript。

![Token Trace 只读索引五个平台的本机会话。Codex 和 WorkBuddy 可相互核对改动与测试，开发者可查阅命令、原始输出和 Token 用量。](docs/figure/overview.svg)

<a id="安装与启动"></a><a id="linux"></a><a id="windows"></a><a id="直接运行-python"></a>

## 快速开始

需要 Python 3.8+。部分压缩记录需要 [zstd](docs/reference/data.md#各平台的统计口径)。

- **Windows**　下载并双击 [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat)。
- **Linux**　安装 [deb 包](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb)，运行 `token-trace`。

启动后打开[本机会话页](http://127.0.0.1:8765/)，或在项目目录新开终端使用 `tt`。[源码运行与升级](docs/INSTALL.md)

<a id="agent-接入"></a><a id="安装技能"></a>

## 跨 Agent 接续

在项目目录运行以下命令，按工作区查找之前的会话。

```bash
tt handoff --here
```

只有一个匹配时，交接单先给出当前状态、最近用户要求、最后助手结论和下一步，再列出**已完成、曾失败、待验证**的证据与原文块号。多个会话匹配时，按来源、时间和最近操作选择，再运行 `tt handoff SID`。

例如，WorkBuddy 修改了订单服务的缓存逻辑，随后由 Codex 排查 CI。在支持命令行的助手中可以直接提出以下要求。

> 用 tt 找到 WorkBuddy 在当前项目里修改缓存的会话。核对最后一次改动、本地测试和 CI 日志。列出还没验证的事项，附上原文块号。先不要改代码。

![首次并发测试失败，修改 lru.go 后本地测试通过，读取 CI 日志时发现同名失败](docs/figure/demo-trace.svg)

这段虚构记录中，`#62 → #63` 确认本地测试通过，`#72 → #73` 的 CI 日志仍有同名失败。要判断修复是否生效，还需核对 CI 运行 18427 的提交号与 `#79 → #80` 中的本地提交列表。

<a id="功能"></a><a id="命令行"></a><a id="用-tt-查会话"></a><a id="从一句回复查到执行过程"></a><a id="回查工具执行过程"></a>

### 工具调用与测试结果

网页中点击交接单的块号即可查看原文。在终端用 `tt sessions --here` 选会话，再按文件、命令或块号查询。以下编号对应上图。

```bash
tt actions --sid SID --file lru.go       # 文件操作与对应的差异
tt commands --sid SID --q "go test"      # 测试命令与返回
tt around SID 62 --before 0 --after 1    # 请求及紧邻的结果
tt block SID 73                          # CI 日志原文
```

后台任务的首次返回可能只有进程编号。若记录完整，可沿[轮询记录](docs/api-detail/sessions.md#工具执行)核对最终输出和退出码。

<a id="示例提示词"></a>

## 典型场景与提示词

以下提示词可直接发给能调用 `tt` 的 Agent。[安装指引](docs/guide/integrations.md#安装-skill) · [SKILL.md](skills/token-trace/SKILL.md) · 本机下载 `/skill`

### 开发接续与验证

- **找回压缩前的要求**

  > 用 tt 对照最近一次压缩前后的用户原话，列出新增、更正和未完成的要求，附原文块号。

- **复现首次通过的测试**

  > 用 tt 找到这个测试首次通过时的命令、目录和输出，与最近一次失败对照，标明差异和未知项。

- **等待另一位 Agent**

  > 用 tt 等待会话 `SID` 本轮结束，返回结束时间和答复，再核对测试输出。超时请保留续等游标。

[`tt wait SID --reply --json`](docs/USAGE.md#轮次等待) 只读查询状态和答复，`SID` 为完整会话 ID。[投递与唤醒](docs/guide/relay.md)由宿主负责。

### 文档回溯与复用

- **恢复修改前的原文**

  > 用 tt 找回报告上次改写前的原文。逐段列出差异，标注缺失内容，不要覆盖现有文件。

- **沿用历史工作流程**

  > 用 tt 找到上月写月报的会话，沿用当时的资料来源、结构和文风，按本季度记录起草季报。

### 上下文与工具开销

- **排查重复注入**

  > 用 tt 按占用量列出反复注入的插件说明和技能目录，区分有调用记录和无法确认使用的条目。

- **对比工具开销**

  > 用 tt 对比最近七天与前七天的 Bash 调用，列出重复命令、大段输出、失败重试及可查的积分消耗。

<a id="在网页里看同一段会话"></a>

## 会话与用量

![订单服务的会话概览，包含 23 次模型调用、82 个上下文块和一次压缩](docs/figure/demo-session.png)

这段记录经历了一次上下文压缩。按调用浏览可查看当时的上下文，按块检索仍能找到压缩前的原文。工具返回占归档字符数的 **83.5%**，可从单条日志反查哪些调用反复携带了它。

<a id="上下文与用量"></a><a id="哪段输出反复占用上下文"></a><a id="分析上下文开销"></a>

```bash
tt waste --here --priority    # 按累计携带量定位大段输出和重复读取
tt compare --here --days 7    # 对照最近两周的输入量、缓存未命中和重试
```

<details>
<summary>会话索引、工作交接与全局统计截图</summary>

![按工作区、平台和日期浏览本机会话](docs/figure/demo.png)

![交接单按状态列出操作，点击块号可核对原文](docs/figure/demo-work-handoff.png)

![全局统计中的用量和费用构成](docs/figure/demo-stats.png)

</details>

<details>
<summary>工具返回的累计携带量与脱敏分享图</summary>

![同一段日志约 3,440 token，被 16 次有输入用量的调用携带](docs/figure/demo-carry.svg)

累计携带量由块的估算 token 数乘携带次数得到。实际费用还取决于模型价格和缓存命中情况。[统计口径](docs/reference/data.md) · [用量分析 API](docs/api-detail/analytics.md)

</details>

<a id="设计约束"></a><a id="双模式"></a><a id="数据源"></a>

## 架构

`tt` 将各平台记录解析成**上下文块**和**模型调用**，通过块号关联消息、工具返回和当次用量。服务端按需生成 HTML 和 JSON，长日志按分片加载。

![五个来源经统一解析和索引，供本机网页、命令行及只读 API 查询](docs/figure/architecture.svg)

[架构详解](docs/reference/architecture.md) · [页面体积实测](docs/reference/benchmarks.md#readme-示例的页面体积) · [配置与隐私](docs/guide/config.md)

磁盘索引默认关闭。隐私会话从公开查询中排除，首页默认保留汇总用量。真实会话导出的 HTML 可能含原文。向 Agent 提供记录前请确认宿主的转发范围。

## 文档

[文档目录](docs/README.md) · [单会话只读 MCP](docs/guide/integrations.md#只读-mcp) · [JSON API](docs/API.md) · [已知限制](docs/reference/limits.md) · [版本记录](docs/RELEASE.md#版本与更新)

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
