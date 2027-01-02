# Token Trace

[English](README.en.md) · [下载最新版](https://github.com/The-garden-of-sinner/token-trace/releases/latest) · [快速开始](#快速开始) · [用法示例](#用法示例) · [界面与统计](#界面与统计) · [交接示例](docs/guide/handoff-example.md) · [文档](docs/README.md)

**Token Trace（`tt`）是跨会话、跨平台的本地 AI Agent 会话索引与上下文交接工具。** 按项目检索对话、工具调用和原始输出，接续开发任务，分析 Token 开销。

支持 WorkBuddy、Codex、ZCode、DeepSeek Harness、Antigravity 和 OpenCode。只读本机记录，默认使用内存索引。零第三方 Python 依赖，零 JavaScript。

![Token Trace 从六种本机记录建立会话索引，供 Agent 交接任务、按块号回查原文和分析用量](docs/figure/overview.svg)

## 快速开始

需要 Python 3.8+。部分压缩记录需要 [zstd](docs/reference/data.md#各平台的统计口径)。

- **Windows**　下载并双击 [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat)。
- **Linux**　安装 [deb 包](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb)，运行 `token-trace`。

启动后会自动打开[会话首页](http://127.0.0.1:8765/)，在项目目录新开终端即可用 `tt`（`tt --help` 查看主命令）。无头启动、源码运行、uv/pipx 安装与升级见 [INSTALL.md](docs/INSTALL.md)。

让 Agent 使用 `tt` 前，先装 [Skill](docs/guide/integrations.md#安装-skill)：取仓库里的 [SKILL.md](skills/token-trace/SKILL.md)，或在服务启动后从 [http://127.0.0.1:8765/skill](http://127.0.0.1:8765/skill) 下载放进助手的技能目录。

<a id="示例提示词"></a>

## 用法示例

装好 Skill 后，直接用平时的说法提需求就行，不用自己记参数。下面前五类是最常见的日常用法，第六类用于等待另一个正在跑的 Agent。

### 1. 接着同平台以前的会话写东西

> 用 `tt` 翻一下我上个月写月报 A 的会话，参考当时的资料来源、结构和文风，帮我把年度总结 B 写出来。

**Agent 随后会怎么做：** 用 `tt search "月报 A" --from YYYY-MM-DD --to YYYY-MM-DD` 按关键词和时间段找到那次会话（必要时加 `--src` 限定平台）；再用 `tt brief SID --last 10 --per-turn` 快速读每轮要求和成品，需要看全文或引用的文件时用 `tt block SID <块号>` 和 `tt actions --sid SID` 按需拉取。

### 2. 跨平台接手别人的任务，先查有没有漏再接着改

> 用 `tt` 看一下 *WorkBuddy* 刚才改缓存那段，先核对下有没有遗漏或没跑完的检查，没问题再接着往下改。

**Agent 随后会怎么做：** 在项目目录跑 `tt handoff --here --src workbuddy` 选定会话（默认排除当前会话），拿到最近要求、修改回执、曾失败和待验证事项；再用 `tt audit SID` 核对上一轮“已完成”的说法有没有工具回执兜底，必要时用 `tt actions --sid SID --file ...`、`tt commands --sid SID` 和 `tt block SID <块号>` 查差异与日志，最后对照当前 `git status` 再动手。

### 3. 上下文压缩或长会话后，找回改前内容或第一次跑通的命令

> 你没有备份修改之前的文档吗？用 `tt` 翻一下这次会话的历史，把改之前那版找回来。
>
> 怎么又跑不通了？用 `tt` 查一下第一次测试跑通时用的命令和参数，看看当时是怎么做的。

**Agent 随后会怎么做：** 用 `tt handoff SID` 查看最近压缩前后的用户要求块号（指定 `SID` 查自己时不会排除当前会话）；用 `tt search "关键词" --sid SID --kind user` 找早先的原话，用 `tt actions --sid SID` 和 `tt block SID <块号>` 找改写前的记录；查测试时用 `tt commands --sid SID --q "pytest"`（或 `go test`）筛出首次通过与最近失败，再用 `tt timeline SID --around <块号>` 对照前后输出、目录和退出码。

### 4. 看看哪些插件和技能一直占着上下文却没怎么用

> 用 `tt` 帮我看看哪些插件和技能一直占着上下文，但我平时其实没怎么用过。

**Agent 随后会怎么做：** 跑 `tt waste --here --priority`（加 `--max-sessions 0` 看整个项目）按累计携带量列出反复注入的插件说明和技能清单；再配合 `tt actions --here`、`tt search` 对照实际调用记录，把确实看到调用的和可见记录里没出现的分开说明（不把“没记录到”直接等同于“从未用过”）。

### 5. 看某个工具或命令是不是开销变大了，值不值得优化

> 用 `tt` 看看最近 `bash` 调用和报错重试是不是变多了，大概花了多少 token 或积分，值不值得优化一下。

**Agent 随后会怎么做：** 用 `tt compare --here --days 7` 对照最近 7 天和前 7 天的输入量、缓存未命中和失败后重试；用 `tt waste --here --by-tool` 全量汇总各工具的累计携带量，再结合 `tt waste --here --priority --reason repeated_read` 和 `tt commands --here` 找出大输出、重复读取与高频失败命令，连同可见积分和估算成本一起给出判断。

### 6. 等另一个 Agent 这轮跑完，把结论和测试结果带回来

> 我刚让 *OpenCode*（或 *Codex*）去修那个单测了，你用 `tt` 等它这轮跑完，把结论和测试结果带回来。

**Agent 随后会怎么做：** 跑 `tt wait SID --reply --json` 只读守候本轮结束（等未来新轮次时在发送前先加 `--next`）；超时就保留 `meta.wait_cursor` 续等；拿到终态后核对 `ended_at` 与 `final_reply`，再用 `tt commands --sid SID` 或 `tt audit SID` 核实实际测试输出。投递消息和唤醒由宿主负责，见[跨平台接力](docs/guide/relay.md)。

> Codex 记录里的内嵌图片默认只留占位符，需要原图时可用 `tt images SID <块号> --save /tmp/tt-images` 按需导出，详见[块内嵌图片](docs/USAGE.md#块内嵌图片)。

## 界面与统计

![按工作区、平台和日期浏览本机会话](docs/figure/demo.png)

<details>
<summary>会话概览与全局统计截图</summary>

![订单服务的会话概览，包含 23 次模型调用、82 个上下文块和一次压缩](docs/figure/demo-session.png)

![全局统计中的用量和费用构成](docs/figure/demo-stats.png)

</details>

终端里也可以直接排查开销和对照两期用量：

```bash
tt waste --here --priority    # 按累计携带量定位大段输出和重复读取（默认最近 12 个会话，--max-sessions 0 查全项目）
tt compare --here --days 7    # 对照最近两周的输入量、缓存未命中和重试（默认覆盖两期全部匹配会话）
```

全量扫描时终端会实时显示进度，按 Ctrl+C 可取消；脚本里加 `--progress` 把进度写到 stderr，stdout 仍保留干净 JSON。累计携带量按块的估算 token 数乘以有输入用量的携带次数计算，实际费用还取决于模型价格和缓存命中。[统计口径](docs/reference/data.md) · [用量分析 API](docs/api-detail/analytics.md)

## 交接与回查示例

想看一次完整的跨 Agent 交接单长什么样、以及怎么按块号把改动、本地测试和 CI 日志串起来，见独立文档：

- **[跨 Agent 交接示例：订单服务缓存排查](docs/guide/handoff-example.md)**（含交接单与执行轨迹图、终端回查命令和边界说明）

<details>
<summary>离线体验 · 无需本机会话</summary>

下载单文件 HTML [demo-handoff.html](docs/demo/demo-handoff.html) 后用浏览器打开，展开 `#63` 和 `#73` 对照结果；或在源码目录直接回放同一份虚构样本：

```bash
python3 -B core/cli.py demo --handoff
python3 -B core/cli.py demo --block 63
python3 -B core/cli.py demo --block 73
```

[其他运行方式](docs/USAGE.md#离线演示)

</details>

## 隐私与本地边界

`tt` 只读本机已有会话记录，不修改、不回写，也不执行历史命令。默认只在内存建立索引，磁盘缓存需显式开启（`--cache-db`）；隐私会话从公开查询中排除，首页默认保留其汇总用量。内置的携带量分享图只含统计数字，不含原文；导出的 HTML 与真实界面截图可能含原文，转发前请确认范围。详见[配置与隐私](docs/guide/config.md)。

## 架构

`tt` 将各平台记录解析成**上下文块**和**模型调用**，通过块号关联消息、工具返回和当次用量。服务端按需生成 HTML 和 JSON，长日志按分片加载；命令行与只读 MCP 复用同一本机查询服务。

[架构图与实现细节](docs/reference/architecture.md#架构一览) · [页面体积实测](docs/reference/benchmarks.md#readme-示例的页面体积)

## 文档

- 上手：[文档目录](docs/README.md) · [使用手册](docs/USAGE.md) · [安装与升级](docs/INSTALL.md) · [功能与界面](docs/guide/features.md)
- 接入与示例：[交接示例](docs/guide/handoff-example.md) · [安装 Skill](docs/guide/integrations.md#安装-skill) · [只读 MCP](docs/guide/integrations.md#只读-mcp) · [投递与唤醒](docs/guide/relay.md)
- 数据与接口：[JSON API](docs/API.md) · [会话与交接字段](docs/api-detail/sessions.md) · [统计口径](docs/reference/data.md) · [架构与实现](docs/reference/architecture.md)
- 其他：[配置与隐私](docs/guide/config.md) · [已知限制](docs/reference/limits.md) · [版本记录](docs/RELEASE.md#版本与更新) · 当前版本 `v2.3.2`

## License

[MITNC-1.0](LICENSE) · Source-available，含针对 Anthropic 及相关方的限制。使用条件以许可证原文为准。
