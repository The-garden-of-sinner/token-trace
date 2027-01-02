# 使用手册

[文档目录](README.md) · [网页](#页面导航) · [命令速查](#命令速查) · [工具记录](#工具执行记录) · [工作交接](#会话接续) · [等待](#轮次等待) · [用量](#用量对照) · [离线示例](#离线演示)

## 页面导航

[启动服务](INSTALL.md)后，首页按工作区列出会话。选定会话可按轮次或调用查看上下文。下图及下文块号来自同一段[虚构记录](#离线演示)。

![会话概览中的调用、上下文组成与工具入口](figure/demo-session.png)

| 目标 | 页面与操作 |
| --- | --- |
| 查某天的用量 | 首页日期默认按调用日，起止均包含。选同一天可查当日，跨天会话只计范围内的调用。按会话修改日筛选则计入整段会话。[时间范围与对账](reference/data.md#首页范围与对账) |
| 按关键字找原话 | 「全文搜索」查看片段，「按块检索」汇总同一块内的命中。点结果打开原文，切换分片查看其他命中 |
| 复查工具返回 | 会话概览的「工具开销」默认列前 8 项。点「请求」「本次」「上次」查看参数和输出，跨压缩重读另列 |
| 追踪上下文变化 | 从会话进入趋势、块地图或压缩事件。由单次调用的上下文清单打开原文，也可从块反查携带它的调用 |
| 统计多个项目 | 「全局统计」查看用量和成本拆分。「排行」按块或调用排序，进一步[按天或模型取数](api-detail/analytics.md#分组聚合) |

<a id="在网页查看与复制交接单"></a>

### 交接单查看与复制

在会话概览选择「工作交接」。页面分两部分：上半部是接手简报（当前轮次状态、最近用户要求原话节选、最近助手回复、具体下一步和只读核对命令），下半部是按历史执行记录判定的证据核验三栏（已完成、曾失败、待验证）。点块号核实原文。右侧文本可手动全选复制，与 `tt handoff SID` 默认输出一致。对话简报视图含对话节选，仅供本机接手使用；页面底部可切换为不含对话原文的纯证据视图（对应 `tt handoff SID --evidence-only`）。

![工作交接页中的证据块号和复制框](figure/demo-work-handoff.png)

<a id="分享真实会话的携带量"></a>

### 携带量分享图

在会话概览展开「预览脱敏分享图」，检查数字后下载 SVG。图中省略标题、路径、会话 ID、时间、模型、工具名称、命令及正文。整页 HTML 导出可能包含会话原文。

图片展示累计携带量最大的单条工具结果。占比的分母为本会话中同一工具全部返回的累计携带量，只统计有输入用量的调用。没有符合条件的结果时不显示入口。压缩后的保留范围不明确时，估算值可能偏高。

<a id="agent-cli"></a><a id="安装与命令入口"></a><a id="windows-安装与迁移"></a><a id="本地安装命令行工具"></a>

## 命令行查询

下文使用 `tt`。[安装与命令入口](INSTALL.md#命令入口)列出源码、deb、Windows、uv 和 pipx 用法。常规查询按需启动或复用本机服务，不重启已有服务或打开浏览器。`SID` 指带平台前缀的完整会话 ID。块号从 0 开始，只在对应会话中有效。

### 命令速查

| 任务 | 命令示例 |
| --- | --- |
| 选会话 | `tt sessions --here --limit 5` |
| 从当前项目接续（v2.3.0） | `tt handoff --here` |
| 接手简报（状态＋对话节选＋证据） | `tt handoff SID` |
| 纯证据核验（不含对话原文） | `tt handoff SID --evidence-only` |
| 核验助手完成声明与执行证据 | `tt audit --here` 或 `tt audit SID` |
| 纯上下文摘录（不做证据判定） | `tt brief SID --last 5 --budget 4000` |
| 等待另一个 Agent（v2.3.1） | `tt wait SID --reply --json` |
| 跨平台找结论 | `tt search "连接池" --group --kind user,assistant --exclude-sid SID` |
| 检索时排除当前会话 | `tt search "关键词" --exclude-self` |
| 核对命中前后文 | `tt timeline SID --around 59 --before 5 --after 15`（或 `tt timeline SID 59`） |
| 只读新增消息 | `tt timeline SID --after-idx 59 --limit 10` |
| 展开大块 | `tt block SID 59 --around-pos 12000 --limit 800` |
| 读取 Codex 块内嵌图片 | `tt images SID 73 --save /tmp/tt-images` |
| 查文件操作 | `tt actions --file internal/cache/lru.go --operation write --here` |
| 按命令或输出查文件名 | `tt commands --q lru.go --here` |
| 查失败命令 | `tt commands --failed --days 7` |
| 按工具汇总累计携带量 | `tt waste --here --by-tool` |
| 查重复操作 | `tt waste --sid SID --min-tokens 2000` |
| 按累计携带量核查开销（v2.3.0） | `tt waste --here --days 7 --priority --limit 5` |
| 只看某类开销命中 | `tt waste --sid SID --priority --reason repeated_injection` |
| 对比最近七天与前七天（v2.3.0） | `tt compare --here --days 7` |
| 对比指定日期及其前一等长区间 | `tt compare --sid SID --from 2026-12-20 --to 2026-12-26 --json` |
| 合计主会话和子代理的用量 | `tt tree SID` |

- `tt --help` 列出主命令；`around`、`carry`、`relay`、`demo` 作为兼容或辅助命令保留可用（不在主帮助列表展开，可用 `tt CMD --help` 查看参数，主帮助末尾也会列出它们的入口提示）。`--json` 输出结构化结果。`--fresh` 检查源记录更新，`wait` 和 `relay` 不需要此参数。常规查询失败退出码为 1，参数错误为 2。
- **视图合并与兼容别名**：`around` 已并入 `timeline`——推荐写 `tt timeline SID --around 62` 或 `tt timeline SID 62`（前后条数用 `--before`/`--after`，默认 5 和 8），`tt around` 是等价兼容别名，交接单和 `waste --priority` 里印出的 `tt around ...` 回查命令保持完全一致的输出。`carry` 已并入 `waste --by-tool`（按平台和工具汇总全部匹配会话的结果携带量，读轻索引 digest，不受 `--max-sessions` 12 会话上限约束；支持 `--days`/`--from`/`--to` 按会话修改日圈选整段会话；不支持 `--reason`/`--min-tokens`/`--max-sessions`），`tt carry` 是等价兼容别名。块级浪费核查 `waste` 仍默认最近 12 个匹配会话。
- `--here` 与 `--ws` 互斥。`--days` 包含今天，会话列表按最近修改日，检索和操作按消息发生日。`actions`、`commands`、`waste` 默认扫描最近 12 个匹配会话，`--max-sessions 0` 扩到全部匹配项。
- 日期区间可加 `--from YYYY-MM-DD` / `--to YYYY-MM-DD`（含端点，允许只给一端，与 `--days` 互斥；`compare` 仍须成对）。`search` 的 `--from/--to` 与 `--days` 一样按消息发生日过滤；`carry` 的日期按会话修改日圈选整段会话并在 `meta.date_basis` 标明 `session_mtime`。
- **排除会话**：跨会话命令（`sessions`、`search`、`actions`、`commands`、`waste`、`carry`、`compare` 以及 `handoff --here`、`audit --here/--ws`）支持 `--exclude-sid SID1,SID2`。每项可写完整 SID 或裸 UUID（自动匹配 WorkBuddy 裸 UUID（不区分大小写）以及 `codex-`、`antigravity-`、`dsh-`（如 `dsh-session-<uuid>`）、`zcode-`、`opencode-`（如 `opencode-ses-<uuid>`）前缀对应的会话，下划线紧邻形式如 `session_<hex>` 不误配），响应 `meta.excluded_sids` 回显实际排除的公开会话 ID（只在传了 `exclude_sid` 时返回；若为空列表说明未匹配到公开会话）。CLI 会检查旧服务是否真的执行了 `exclude_sid`。
- **排除当前会话**：跨会话命令加 `--exclude-self`，由 CLI 读取 `CODEBUDDY_SESSION_ID`（兼容 `CLAUDE_SESSION_ID`）或 `CODEX_THREAD_ID` 识别当前会话并合并进 `exclude_sid` 发给服务端（不在常驻服务进程里读环境变量）；识别不到时报错退出（退出码 1），不会静默放行。识别不到的环境（如其他未注入会话 ID 的平台）请用 `--exclude-sid` 显式指定。除 `handoff --here` 默认排除自己外，其余命令默认不排除，以免找回本会话压缩前原话时漏搜。
- **批量排除基准会话**：设环境变量 `TT_EXCLUDE_SID=id1,id2` 可与 `--exclude-sid` 合并，作用于所有跨会话查询（不污染 `handoff SID` 等单会话命令）。脚本里 `export TT_EXCLUDE_SID=...` 一次即可让内部全部 `tt` 查询避开指定基准会话。
- **参数一致性**：`search` 的关键词可写位置参数或 `--q`（二选一，内容不同则报错），`actions`/`commands` 的关键词同样支持位置参数或 `--q`。块类型 `--kind` 在 `brief` 只支持 `user,assistant`，在 `search`/`around`/`timeline` 支持 `user,injected,tool_result,tool_call,assistant`（`--kind` 仅配 `--scope blocks` 或 `all`）。`search` 的块号区间用 `--from-idx`/`--to-idx`（等价于 `--after`/`--before`，含端点绝对块号），注意不要与 `around` 的 `--before`/`--after`（中心块前后条数）混淆。
- `waste`、`actions`、`commands`、`carry`、`compare` 较慢时在终端显示已处理会话数。加 `--progress` 可在管道里看进度，加 `--no-progress` 关闭。进度写入 stderr，`--json` 的 stdout 只含完整结果。Ctrl+C 取消查询并返回 130，已开始的解析可能稍后才结束，共享索引仍会继续构建。

<a id="从工具调用查到结果"></a>

### 工具执行记录

按文件或命令定位工具请求，再按结果块号读取返回。示例中的 `SID`、文件名和块号需替换为实际值。

```bash
tt actions --sid SID --file lru.go --json
tt commands --sid SID --q "go test" --json
tt timeline SID --around 62 --before 0 --after 1   # 兼容别名：tt around SID 62
tt block SID 63
```

`idx` 是请求号，`result_idx` 是关联的返回号。上例中两块相邻，因而可以一次读出。并行执行时返回可能出现在更远处，按实际编号分别读取。`link_basis` 会标明按 ID 匹配还是按顺序关联。查看 `tt handoff SID --json` 中的 `failed[].retry_refs`，可以继续核对同一命令后来通过时的输出。

后台任务的首次返回可能只有进程编号。沿 [`execution.steps`](api-detail/sessions.md#工具执行) 查后续轮询，按 `final_idx` 定位最后一次返回。读取 CI 日志的进程退出码与日志里的测试结果要分开判断。

<a id="查询自己的会话"></a>

### 会话接续

在项目目录执行 `tt handoff --here`，按当前目录向上匹配最近的公开工作区。需要 v2.3.0 及以上版本，旧版可用 `tt sessions --here` 和 `tt brief SID`。

| 返回结果 | 下一步 |
| --- | --- |
| 一份交接单 | 先看当前状态、最近用户要求与最近助手回复明确意图和边界，再从待核对项的块号核实执行证据，并用末尾的只读命令核对当前工作树 |
| 多个候选 | 默认列出最近 3 个候选。对照最近请求、标题、修改时间和最后操作，复制所选条目下的 `tt handoff SID` 命令 |
| 没有匹配 | 检查项目目录、筛选条件和[数据目录](reference/data.md#默认读取位置)。命令不会自动扩大查询范围 |

中文和 JSON 候选默认给出最近请求的块号和节选。短追问最多带出两条此前的要求，标题可能仍是旧话题。多分片会话标明“主分片”，打开交接单后再核对最新轮次。每条候选的标题与请求合计最多 160 字，共用本页的 `--context-chars` 预算。`--evidence-only` 关闭标题和原话，复制命令也保留这个选项。

`--here` 可加 `--src workbuddy`、`--exclude-sid SID1,SID2`、`--exclude-self`、`--limit 3` 或 `--offset 3`。`handoff --here` 默认按 `CODEBUDDY_SESSION_ID`（兼容 `CLAUDE_SESSION_ID`）和 `CODEX_THREAD_ID` 排除当前 WorkBuddy 或 Codex 会话，加 `--include-self` 可保留；其余显式 `--exclude-sid` 与 `TT_EXCLUDE_SID` 照常合并。直接指定 SID 时不自动排除。两种方式均支持 `--json` 和 `--budget 900`（证据三栏的预算）。

指定 `SID` 或 `--here` 唯一匹配时，CLI 和网页默认附上最近最多 3 条用户要求和最近请求之后的助手回复。**`tt handoff SID --json` 也带对话节选**。默认预算为 `--context-chars 1600`。仅需核验记录时加 `--evidence-only` 或 `--context-chars 0`。`--lang en` 的文本输出只列英文标签和块号，JSON 不随显示语言改变。直接 GET 交接接口默认不含对话节选。

建议优先参考最近请求后的操作。明确要求继续验证时会回看上一段，旧风险仍列在证据栏。WorkBuddy 新版记录带 `acp-terminal-state` 时按原生轮次终态展示；缺少该记录的旧会话只在本轮末尾完整答复带 `message.usage` 且之后无工具块时推断已结束，文案会标注“推断”且依据为 `inferred_final_reply`，其余仍只能把助手回复和后台进程退出状态当作线索。Codex 的最新答复如果在另一分片，会附分片号，主分片的操作记录可能来自较早轮次。

只想多看几轮原话和操作时，用 `tt brief SID --last 10 --budget 8000`。默认各取最近 5 条用户和助手消息，显示不全时首行提示条数与截短情况。要连续阅读请用 `tt timeline SID`。

要专门核验助手最近一轮的完成声明是否已有执行证据支撑，用 `tt audit SID`（单会话）或 `tt audit --here --days 7`（按工作区与修改日批量审计，支持 `--ws`、`--src`、`--exclude-sid`、`--exclude-self`、`--status verified,unverified,contradicted,stale`、`--limit`、`--offset`、`--max-sessions`、`--evidence-only` 与 `--context-chars`）。

<a id="压缩后找回用户要求和验证命令"></a>

### 压缩前后的原文定位

`tt handoff SID` 列出最近一次压缩前后的用户请求。网页可直接打开块号链接，终端可用 `tt timeline SID --around 块号 --before 1 --after 2`（兼容别名 `tt around`）查看上下文。缺少块号时按关键词检索。

```bash
tt search "singleflight" --sid SID --kind user
tt commands --sid SID --q "go test"
```

指定 `--sid` 且未分组时，`tt search` 默认最多返回 10 条，显式指定 `--per` 可以再限制每个会话的条数。跨会话或分组检索默认每个会话最多 2 条。搜索结果中可能包含压缩摘要。核对消息类型和时间，确认最近的补充或更正是否仍指同一个任务。

带关键词的结果支持翻页：显式传 `--offset N`（含 `--offset 0`）时 `tt search` 走块级精确检索接口 `/api/find` 分页，按块给出 `idx`、`label`、`snippet` 与块内命中次数 `count`，分页信息看 `meta.total`、`meta.offset`、`meta.limit` 与 `meta.next`；文本输出在有下一页时提示「下一页可加 --offset N」。关键词 `--offset` 模式不支持 `--group`（需去掉分组翻页），`--scope` 仅支持 `blocks`；不传 `--offset` 时保持原 `/api/search` 片段列表行为不变。无关键词的 `--sid` 列表模式原本就支持 `--offset`，行为不变。

<a id="块内嵌图片"></a>

### 块内嵌图片

Codex 记录中的内嵌图片在解析和检索时只保留格式、尺寸与体积占位，不进入上下文和索引。需要查看原图时，先用 `tt block` 或 `tt search` 找到带 `[图片 ...]` 或 `_tt_img` 的块号，再按块号按需读取：

```bash
tt images SID 73
tt images SID 73 --save /tmp/tt-images
tt images SID 73 --image 1 --save /tmp/tt-images
```

默认只列图片元信息（格式、宽高、体积、sha256 前 12 位），不打印 base64。加 `--save DIR` 会把可取的内嵌位图（PNG/JPEG/GIF/WebP）保存为 `SID-b块号-i序号.扩展名` 并输出绝对路径，可直接交给能看图的工具或模型；下载后核对元信息中的 sha256。`--image N` 只处理块内指定序号（从 0 起），`--json` 输出合并后的结构化结果。外链图只显示链接，不代为下载。仅支持 Codex 会话的主分片，其他来源和非主分片不提供；源文件改写后旧块号核对不一致会报错，可加 `--fresh` 刷新会话索引后重试。

<a id="对照工具开销"></a>

### 用量对照

`tt waste --here --priority` 先列扫描范围、命中次数、去重块数、估算携带量和开销集中的会话与工具，再按块给出依据与建议。默认查最近 12 个匹配会话。`--limit` 只改每页条数，要查全部匹配会话加 `--max-sessions 0`。范围很大时可先用 `--days 7` 或 `--sid SID` 缩小范围。

切换到网页「工具开销」可按原因筛选。CLI 用 `--reason` 选择 `large_result`、`repeated_read`、`repeated_shell`、`repeated_failure` 或 `repeated_injection`。例如 `tt waste --here --priority --reason repeated_read` 会分别标记同一压缩区间和跨压缩的重读。读 JSON 时看 `meta.filtered` 核对当前筛选合计，`meta.top_sessions` 和 `meta.top_tools` 给出分页前的分组统计。跨压缩重读可能是恢复上下文所需，累计估算不能直接折算为可节省费用。[计算规则](api-detail/sessions.md#开销核查优先级)

`tt compare` 需要 `--here`、`--ws 目录` 或 `--sid SID`。默认将最近 7 天（含今天）与前 7 天对照，覆盖两期全部匹配会话。用 `--days N` 或成对的 `--from`、`--to` 调整区间。显式设 `--max-sessions 12` 会在两期候选中只取最近修改的 12 个，可能排除整个前期。核对任务量、模型和覆盖范围后，再比较每次输入、未命中和失败后重试。

网页「用量对照」默认只查当前会话，以最近一次有时间的调用或工具请求日为截止日。要对照项目历史，将范围切到「整个工作区」再点「对照前一期」。日期保持不变，工作区路径精确匹配，涵盖该路径下各来源的可见会话。重试块号链接到发生重试的原始会话。

<a id="等待一轮工作结束"></a>

## 轮次等待

`tt wait` 需要 v2.3.1 的命令和服务。先确认目标 SID，以下三种用法按任务选择。

| 时机 | 用法 |
| --- | --- |
| 已投递请求 | `tt wait SID --reply --json` 等最近一轮，已有终态立即返回 |
| 还未投递 | `tt wait SID --next --timeout 3600 --json` 先建立观察起点，等此后出现的第一轮。会跳过已经开始的工作 |
| 来源没有明确终态 | `tt wait SID --allow-idle 120 --reply --json` 允许返回静默 120 秒的候选结果。已知未决工具或审批会阻止推断 |

| 退出码 | 状态 | 接手方怎样处理 |
| --- | --- | --- |
| 0 | `completed` | 已见本轮结束。核对正式回复、时间与引用。需要判断测试或发布是否成功时继续查验对应回执 |
| 1 | `failed` | 来源报告本轮终止错误 |
| 3 | `aborted` | 来源报告取消或中断 |
| 4 | `timeout` | 等待已到期。不要据此报告目标任务失败 |
| 5 | `idle` | 显式允许的静默推断，只能报告“暂时没有新活动，尚未确认结束” |
| 6 | `unknown` | 没有可靠终态、轮次归属不清、记录不完整或历史发生替换 |
| 7 | 读取失败 | 检查服务版本、连接和权限。会话转私密后停止，不改查别的会话 |

默认时限 1800 秒，含连接与重试。宿主时限应稍长。参数错误返回 2，Ctrl+C 取消本地等待返回 130。检查退出码、`ok` 和 `data.status`。`--reply` 最多返回 4000 字符，正式答复 `final_reply` 可为空。静默候选 `candidate_reply` 没有确认的结束时间。

<a id="宿主超时后继续等待"></a>

<a id="连续接收后续轮次"></a>

### 连续接收

每个目标只保留一个等待任务。用 `tt wait SID --cursor CURSOR --reply --json` 续等，将 `CURSOR` 替换为下表的完整值。

| 上一条结果 | 传给 `--cursor` 的值 |
| --- | --- |
| `timeout` | `meta.wait_cursor`，继续等原目标 |
| `completed`、`failed`、`aborted` | `meta.next_cursor`，等已接收轮次之后的第一轮 |

即使后续两轮均已完成，使用 `next_cursor` 也会逐轮读取。重新传 `--next` 会跳过已经开始的轮次。按 SID 和 `turn_id` 去重，遇到 `idle`、`unknown`、游标缺失、历史变化、访问受限或用户叫停时停止推进。

<a id="只读核对一次-codex-接力"></a><a id="同一个-codex-会话跨了多个文件"></a><a id="退出证据与时间"></a>

[跨文件状态与时间字段](api-detail/turns.md) · [投递与回执核对](guide/relay.md)

## 隐私模式

在首页为会话或工作区启用隐私后，默认汇总仍包含其用量。选「仅公开」可与公开 API 对账。关闭隐私需要密码。[密码设置与保护范围](guide/config.md#隐私模式)

## 配置

[端口、访问令牌与缓存](guide/config.md) · [数据目录](reference/data.md#默认读取位置) · [Windows 安装与迁移](INSTALL.md#windows-安装与迁移)

<a id="agent-接入skill"></a><a id="只读-mcp-接入"></a><a id="json-api"></a><a id="请求示例"></a>

## 程序与 Agent 接入

- [JSON API](API.md) 提供只读查询、原文和用量导出。
- [`skills/token-trace/SKILL.md`](../skills/token-trace/SKILL.md) 是可独立加载的操作指南，也可从设置菜单或本机 `/skill` 下载。[安装路径](guide/integrations.md#安装-skill)
- [只读 MCP](guide/integrations.md#只读-mcp) 可限制客户端只能查一个会话的摘要、开销线索和可选等待状态。

<a id="不读取本机历史的离线演示"></a>

## 离线演示

| 从哪里开始 | 如何查看 |
| --- | --- |
| 浏览器 | 在 GitHub 文件页下载[中文 HTML](demo/demo-handoff.html) 或[英文 HTML](demo/demo-handoff.en.html)，用浏览器打开。展开 `#63` 和 `#73`，分别查看本地测试和 CI 日志 |
| 本机已有 tt | `tt demo --handoff` 查看交接单。`tt demo --block 73` 查看失败日志，再读 `tt demo --block 74` 核对助手对失败的解释 |
| 已有源码 | 在仓库目录用 `python3 -B core/cli.py` 替换 `tt`，Windows 用 `py -3 -B core/cli.py`。也可以用 `uvx --offline --no-cache --from . tt demo --handoff` |

练习可以按顺序打开用户要求、工具请求、修改差异和命令输出。对照 `#76–77` 的工作区与 `#79–80` 的本地提交列表，检查哪些改动可能尚未提交。它们不能单独证明 CI 验证过哪个版本。

<a id="从命令行复查示例"></a>

### 命令行回放

已安装 uv 和 Git 时可直接运行指定版本。首次执行需联网获取源码，`tt` 不会永久写入 PATH。

```bash
uvx --from git+https://github.com/The-garden-of-sinner/token-trace@v2.3.2 tt demo --handoff
```

### 其他演示选项

`tt demo` 在内存中生成虚构记录，不启动本机服务，不执行记录里的命令。`--json` 输出结构化结果，`--svg example.svg` 导出分享图。`--handoff` 不能与 `--block` 或 `--svg` 同用。

v2.3.1 增加 `--handoff --lang en`、`--html handoff.html` 和 [`--relay`](guide/relay.md)。`--html` 仅可搭配 `--lang`，SVG 与 HTML 都只写新文件。`--relay` 用于复现用户在接力前后插话，不能与 `--handoff`、`--block` 或 `--svg` 同用。
