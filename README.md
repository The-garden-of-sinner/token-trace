# Token Trace

[English](README.en.md) · [下载最新版](https://github.com/The-garden-of-sinner/token-trace/releases/latest) · [快速开始](#快速开始) · [跨 Agent 接续](#跨-agent-接续) · [回查原文](#回查工具调用与原文) · [提示词](#典型场景与提示词) · [用量](#上下文与用量) · [文档](docs/README.md)

**Token Trace（`tt`）是跨会话、跨平台的本地 AI Agent 会话索引与上下文交接工具。** 按项目检索对话、工具调用和原始输出，接续开发任务，分析 Token 开销。

支持 WorkBuddy、Codex、ZCode、DeepSeek Harness、Antigravity 和 OpenCode。只读本机记录，默认使用内存索引。零第三方 Python 依赖，零 JavaScript。

![Token Trace 从五种本机记录建立会话索引，供 Agent 交接任务、按块号回查原文和分析用量](docs/figure/overview.svg)

## 快速开始

需要 Python 3.8+。部分压缩记录需要 [zstd](docs/reference/data.md#各平台的统计口径)。

- **Windows**　下载并双击 [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat)。
- **Linux**　安装 [deb 包](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb)，运行 `token-trace`。

启动后会自动打开[会话首页](http://127.0.0.1:8765/)，在项目目录新开终端即可使用 `tt`：`tt --help` 列出主命令（末尾附兼容与辅助命令提示）。无头启动、源码运行与升级见 [INSTALL.md](docs/INSTALL.md)。

让 Agent 接手前，先装 [Skill](docs/guide/integrations.md#安装-skill)；也可以直接取仓库里的 [SKILL.md](skills/token-trace/SKILL.md)，或在服务启动后从 [http://127.0.0.1:8765/skill](http://127.0.0.1:8765/skill) 下载放进助手的技能目录。

## 跨 Agent 接续

在项目目录运行：

```bash
tt handoff --here
```

只有一个匹配时，交接单会列出最近请求、助手回复和建议核查的下一步。**已完成、曾失败、待验证**的证据都带块号，点击或用 `tt timeline --around`（兼容别名 `tt around`）回查。多个会话匹配时，先看每条的最近请求。遇到“继续”“再测一次”这样的短追问，还能看到此前的要求。选好后，复制对应的 `tt handoff SID` 命令。

网页、中文 CLI 和 JSON 默认带对话节选，候选列表每条最多 160 字。只需要证据时加 `--evidence-only`。想多看几轮原话和操作记录，用 `tt brief SID --last 10`。

例如，WorkBuddy 修改了订单服务的缓存逻辑，随后由 Codex 排查 CI。在支持命令行的助手中可以直接提出以下要求。

> 用 tt 找到 WorkBuddy 在当前项目里修改缓存的会话。核对最后一次改动、本地测试和 CI 日志。列出还没验证的事项，附上原文块号。先不要改代码。

![交接单按状态列出操作，点击块号可核对原文](docs/figure/demo-work-handoff.png)

![首次并发测试失败，修改 lru.go 后本地测试通过，读取 CI 日志时发现同名失败](docs/figure/demo-trace.svg)

这段虚构记录中，`#62 → #63` 确认本地测试通过，`#72 → #73` 的 CI 日志仍有同名失败。要判断修复是否生效，还需核对 CI 运行 18427 的提交号与 `#79 → #80` 中的本地提交列表。

## 回查工具调用与原文

网页里点击交接单的块号即可查看原文。终端里按文件、命令或块号查询（以下编号对应上图）：

```bash
tt actions --sid SID --file lru.go               # 文件操作与对应的差异
tt commands --sid SID --q "go test"              # 测试命令与返回
tt timeline SID --around 62 --before 0 --after 1 # 请求及紧邻的结果（兼容别名 tt around）
tt block SID 73                                  # CI 日志原文
```

后台任务的首次返回可能只有进程编号。若记录完整，可沿[轮询记录](docs/api-detail/sessions.md#工具执行)核对最终输出和退出码。

Codex 记录里的内嵌图片可按块号按需读元信息或保存原图：`tt images SID 73 --save /tmp/tt-images`，详见[块内嵌图片](docs/USAGE.md#块内嵌图片)。

<a id="示例提示词"></a>

## 典型场景与提示词

以下提示词可直接发给能调用 `tt` 的 Agent。[安装指引](docs/guide/integrations.md#安装-skill) · [SKILL.md](skills/token-trace/SKILL.md) · 服务启动后访问 `http://127.0.0.1:8765/skill`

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

## 上下文与用量

![订单服务的会话概览，包含 23 次模型调用、82 个上下文块和一次压缩](docs/figure/demo-session.png)

这段记录经历了一次上下文压缩。按调用浏览可查看当时的上下文，按块检索仍能找到压缩前的原文。工具返回占归档字符数的 **83.5%**，可从单条日志反查哪些调用反复携带了它。

```bash
tt waste --here --priority    # 按累计携带量定位大段输出和重复读取
tt compare --here --days 7    # 对照最近两周的输入量、缓存未命中和重试
```

`waste` 先查最近 12 个匹配会话。看完整项目加 `--max-sessions 0`，只查重复读取加 `--reason repeated_read`。`compare` 默认覆盖两期的全部匹配会话，结果会列出每期的会话数。

全量扫描时，终端会显示已经处理了多少个会话。按 Ctrl+C 可取消。脚本里加 `--progress` 把进度写到 stderr，标准输出仍可单独保存 JSON。

累计携带量按块的估算 token 数乘以有输入用量的携带次数计算，实际费用还取决于模型价格和缓存命中。[统计口径](docs/reference/data.md) · [用量分析 API](docs/api-detail/analytics.md)

<details>
<summary>会话索引与全局统计截图</summary>

![按工作区、平台和日期浏览本机会话](docs/figure/demo.png)

![全局统计中的用量和费用构成](docs/figure/demo-stats.png)

</details>

## 隐私与本地边界

`tt` 只读本机已有会话记录，不修改、不回写，也不执行历史命令。默认只在内存建立索引，磁盘缓存需显式开启（`--cache-db`）；隐私会话从公开查询中排除，首页默认保留其汇总用量。内置的携带量分享图只含统计数字，不含原文；但导出的 HTML 与真实界面截图可能含原文，转发给 Agent 或他人前请确认范围。详见[配置与隐私](docs/guide/config.md)。

## 架构

`tt` 将各平台记录解析成**上下文块**和**模型调用**，通过块号关联消息、工具返回和当次用量。服务端按需生成 HTML 和 JSON，长日志按分片加载；命令行与只读 MCP 复用同一本机查询服务。

[架构图与实现细节](docs/reference/architecture.md#架构一览) · [页面体积实测](docs/reference/benchmarks.md#readme-示例的页面体积)

## 文档

- 上手：[文档目录](docs/README.md) · [使用手册](docs/USAGE.md) · [安装与升级](docs/INSTALL.md) · [功能与界面](docs/guide/features.md)
- 接入 Agent：[安装 Skill](docs/guide/integrations.md#安装-skill) · [只读 MCP](docs/guide/integrations.md#只读-mcp) · [投递与唤醒](docs/guide/relay.md)
- 数据与接口：[JSON API](docs/API.md) · [会话与交接字段](docs/api-detail/sessions.md) · [统计口径](docs/reference/data.md) · [架构与实现](docs/reference/architecture.md)
- 其他：[配置与隐私](docs/guide/config.md) · [已知限制](docs/reference/limits.md) · [版本记录](docs/RELEASE.md#版本与更新) · 当前版本 `v2.3.2`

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
