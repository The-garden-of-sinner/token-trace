# 使用指南

[安装与启动](INSTALL.md) · [查工具调用](#从工具调用查到结果) · [命令速查](#命令速查) · [等待](#等待一轮工作结束) · [网页入口](#页面导航) · [隐私](#隐私模式) · [JSON API](#json-api) · [配置](#配置)

## Agent CLI

### 查询自己的会话

在项目目录执行 `tt handoff --here`。`tt` 从当前目录向上匹配有公开会话的工作区。交接命令需要 v2.3.0 或更高版本的命令和服务。

| 返回结果 | 下一步 |
| --- | --- |
| 一份交接单 | 从待核对项旁的块号开始，用 `tt around SID 块号` 读原文，再核对当前工作树 |
| 多个候选 | 按来源、修改时间和最后操作选定会话，用 `tt handoff SID` 打开。默认列出最近 3 个候选 |
| 没有匹配 | 检查项目目录、筛选条件和[数据目录](DATA.md#默认读取位置)。命令不会自动扩大查询范围 |

`SID` 是完整会话 ID，保留平台前缀。块号从 0 起，只在对应会话中使用。交接单可能含会话 ID 和文件名，分享前先检查内容。

`--here` 可加 `--src workbuddy`、`--exclude-sid SID1,SID2`、`--limit 3` 或 `--offset 3`。有效的 `CODEX_THREAD_ID` 会让 `handoff --here` 排除当前 Codex 会话。直接指定 SID 时不会自动排除。两种方式均支持 `--json` 和 `--budget 900`。

### 从工具调用查到结果

如果要核实某次改动是否经过测试，先查修改记录和测试命令，再按实际的请求号和返回号读原文。以下用[订单服务示例](#不读取本机历史的离线演示)中的文件名和块号说明查法。查询本机记录时请换成自己的 SID、文件名和编号。

```bash
tt actions --sid SID --file lru.go --json
tt commands --sid SID --q "go test" --json
tt around SID 62 --before 0 --after 1
tt block SID 63
```

`idx` 是请求号，`result_idx` 是关联的返回号。上例中两块相邻，因而可以一次读出。并行执行时返回可能出现在更远处，按实际编号分别读取。`link_basis` 会标明按 ID 匹配还是按顺序关联。查看 `tt handoff SID --json` 中的 `failed[].retry_refs`，可以继续核对同一命令后来通过时的输出。

**核对 Codex 后台任务。** 若 `tt brief SID` 里出现多组连续块号，第一组是启动和直接返回，后续各组是等待或轮询。用 `tt actions --sid SID --json` 查看 [`execution.steps`](API.md#codex-异步执行)，再用 `tt block SID 块号` 核对最终输出。看到“进程退出码 0”时仍需确认执行的命令和测试范围。若同时标着“进程编号来自脚本提示”，还要核对脚本启动的是哪个任务。

### 压缩后找回用户要求和验证命令

先用 `tt handoff SID` 查看最近压缩前后的用户请求。网页上可点块号，在终端用 `tt around SID 块号 --before 1 --after 2` 看上下文。缺少编号时，通过关键词找原始消息和命令。

```bash
tt search "singleflight" --sid SID --kind user
tt commands --sid SID --q "go test"
```

指定 `--sid` 且未分组时，`tt search` 默认最多返回 10 条，显式指定 `--per` 可以再限制每个会话的条数。跨会话或分组检索默认每个会话最多 2 条。搜索结果中可能包含压缩摘要。核对消息类型和时间，确认最近的补充或更正是否仍指同一个任务。

### 对照工具开销

**哪些返回值得先看。** `tt waste --sid SID --priority` 将同一块的多种命中原因合并。先看携带量最大的条目，再按提示核实当时的参数、返回和后续调用。跨压缩重读可能是恢复上下文所需。大返回、重复行或未观察到调用都不能单独证明浪费。完整口径见[开销核查优先级](API.md#开销核查优先级)。

**调整工具用法后检查变化。** `tt compare` 需要指定 `--here`、`--ws 目录` 或 `--sid SID`。默认观察最近 7 天（含今天），可用 `--days N` 或成对的 `--from`、`--to`。若今天尚未结束，建议选到昨天为止的完整日期。先对齐任务量和模型，再看每次输入、每次未命中和失败后重试。状态未知、没有正输入记录或仅抽取了部分会话时，先核对覆盖情况。

在会话概览选择「用量对照」可以只看当前会话。默认以最近一次有时间的调用或工具请求日为截止日，便于检查历史会话。改动开始、结束日期后点「对照前一期」，下方的重试块号可回查前后请求与结果。跨会话分析请使用 `tt compare --here`。

### 命令速查

常规查询按需启动或复用本机服务，不会重启服务或打开浏览器。`tt --help` 列出全部命令。`--json` 输出结构化结果，`--fresh` 检查源记录更新。`wait` 和 `relay` 按需核对轮次，无需 `--fresh`。v2.2.1 用户可先用 `tt sessions --here` 选会话，再读 `tt brief SID`。

| 任务 | 命令示例 |
| --- | --- |
| 选会话 | `tt sessions --here --limit 5` |
| 从当前项目接续（v2.3.0） | `tt handoff --here` |
| 按会话核对证据（v2.3.0） | `tt handoff SID --json` |
| 等待另一个 Agent（v2.3.1） | `tt wait SID --reply --json` |
| 跨平台找结论 | `tt search "连接池" --group --kind user,assistant --exclude-sid SID` |
| 看上次做到哪一步 | `tt brief SID --last 5 --budget 4000` |
| 核对命中前后文 | `tt around SID 59 --before 5 --after 15` |
| 只读新增消息 | `tt timeline SID --after-idx 59 --limit 10` |
| 展开大块 | `tt block SID 59 --around-pos 12000 --limit 800` |
| 查文件操作 | `tt actions --file internal/cache/lru.go --operation write --here` |
| 查命令或结果中提到的文件名 | `tt commands --q lru.go --here` |
| 查失败命令 | `tt commands --failed --days 7` |
| 哪个工具的返回内容被带得最多 | `tt carry --here` |
| 查重复操作 | `tt waste --sid SID --min-tokens 2000` |
| 按累计携带量核查开销（v2.3.0） | `tt waste --here --days 7 --priority --limit 5` |
| 对比最近七天与前七天（v2.3.0） | `tt compare --here --days 7` |
| 对比指定日期及其前一等长区间 | `tt compare --sid SID --from 2026-12-20 --to 2026-12-26 --json` |
| 合计主会话和子代理的用量 | `tt tree SID` |

`handoff` 只接受 `--here` 或一个 SID。其他支持 `--ws` 的命令中，`--here` 与 `--ws` 二选一。`--days` 含今天，会话列表按最近修改日，检索和操作按消息发生日。`handoff`、`brief`、`around`、`timeline` 默认核对新记录。

同一 Windows 目录在不同平台记录的斜杠、盘符大小写可能不同。首页、`tt sessions` 和按工作区聚合的统计会统一显示。若该组包含多种原始路径，可展开首页的「按原始路径设置工作区隐私」，分别查看和修改各条规则。

常规查询失败时退出码为 1，命令行参数有误时为 2。`wait` 和 `relay` 有各自的退出码。若 `tt --help` 列出 `handoff`，但运行中服务的 `GET /api/schema` 尚未列出交接接口，可先用 `tt sessions --here` 和 `tt brief SID`。源码服务会从磁盘读取 `/skill`，导出新版技能并不意味着服务已经加载新版路由。

`actions`、`commands` 和 `waste` 默认扫描最近 12 个匹配会话。需要查看全部时用 `--max-sessions 0`，可能耗时较长。时间窗推断的子代理关系、命令状态的文本推断和工具返回携带量都有局限，口径见 [API 说明](API.md#agent-查询)。

### 等待一轮工作结束

接手方可以在自己的后台任务中运行一次 `tt wait`。先用 `tt sessions --here` 确认目标，将下方 `SID` 换成完整 ID。不自动选择最近会话，也不会因为另一位 Agent 开始工作而切换目标。

```bash
tt wait SID --reply --json
tt wait SID --next --timeout 3600 --json
tt wait SID --allow-idle 120 --reply --json
```

消息已经发给目标 Agent 时，用第一条等当前轮。最近一轮有明确终态时立即返回。第二条适合先建立等待、再发消息，只跟踪首次读取之后新出现的第一轮。若当时 Agent 已在处理请求，`--next` 会跳过它。第三条额外接受连续静默 120 秒的候选结果。三条是独立用法。源码入口为 `./start.sh q wait SID --reply --json`，跨平台可用 `python3 -B core/cli.py wait SID --reply --json`。

需要 v2.3.1 命令和服务。升级后使用新启动器打开一次应用。可用 `tt wait --help` 和 `GET /api/schema` 核对能力。旧进程可能读到新版 Skill，但仍不提供新端点。

| 退出码 | 状态 | 接手方怎样处理 |
| --- | --- | --- |
| 0 | `completed` | 已见本轮结束。核对正式回复、时间与引用。需要判断测试或发布是否成功时继续查验对应回执 |
| 1 | `failed` | 来源报告本轮终止错误 |
| 3 | `aborted` | 来源报告取消或中断 |
| 4 | `timeout` | 等待已到期。不要据此报告目标任务失败 |
| 5 | `idle` | 显式允许的静默推断，只能报告“暂时没有新活动，尚未确认结束” |
| 6 | `unknown` | 没有可靠终态、轮次归属不清、记录不完整或历史发生替换 |
| 7 | 读取失败 | 检查服务版本、连接和权限。会话转私密后停止，不改查别的会话 |

#### 宿主超时后继续等待

让命令的 `--timeout` 略短于宿主的超时，给它留出输出结果的时间。举例，先执行第一条命令，若退出码为 4 且 JSON 中含 `meta.wait_cursor`，将它原样替换到第二条命令的 `CURSOR`。

```bash
tt wait SID --timeout 15 --reply --json
tt wait SID --cursor CURSOR --timeout 15 --reply --json
```

游标只记录等哪一轮，不保留正文或凭据，也不会向被观察的 Agent 发送消息。尚未选中下一轮时，保留最初的起点。锁定目标后，只跟踪这一轮。续等会重新校验权限、重新计时。命令被外部直接杀掉、首次未能取得可信快照时，可能拿不到游标。不要自动改成等“最新一轮”。

#### 连续接收后续轮次

用户要求保持联系时，每个会话只保留一个等待任务。接收方在上一轮结果交给用户之前就可以续挂等待，避免处理结果期间漏掉新一轮。使用同一条命令 `tt wait SID --cursor CURSOR --reply --json`，根据状态选择游标。

| 上一条结果 | 传给 `--cursor` 的值 |
| --- | --- |
| `timeout` | `meta.wait_cursor`，继续等原目标 |
| `completed`、`failed`、`aborted` | `meta.next_cursor`，等已接收轮次之后的第一轮 |

如果接收 A 后，B 和 C 都已完成，用 A 的 `next_cursor` 会先取到 B，再用 B 的 `next_cursor` 取 C。每次重新用 `--next` 都会从当时的末尾开始。MCP 的 `tt_wait` 也能把同样的值放进 `cursor` 参数。

对 `idle`、`unknown`、游标缺失、历史变化或访问受限，不自动跳到下一轮。保留已确认的轮次编号并停止自动推进。接收方负责去重、总时限和用户的停止条件。tt 不写对方会话，也不自动启动模型。[查看接力验收](RELAY.md)。

#### 只读核对一次 Codex 接力

只有在双方事先约定收件回执时才需要 `tt relay`。`tt relay new` 离线生成一次性编号，`arm` 和 `verify` 需要已运行的本机服务。下面的 `SID` 指同一个公开的 Codex 会话，`N` 是本次编号，`CURSOR` 来自 `arm` 或上次超时的 `wait_cursor`。

```bash
tt relay new
# 等目标线程发出 READY，使用该轮 tt wait 的 meta.next_cursor
tt relay arm SID N --from-ready READY_CURSOR --json
# 记录起点后，由获授权的发送方投递一次
tt relay verify SID N --cursor CURSOR --timeout 120 --json
```

读取顶层 `status`。`ready` 仅确认起点，`confirmed` 仅确认收件，`timeout` 沿用返回的游标续等，`stopped` 停止自动推进。用户先插话时，按 `review_cursor` 复核，不能跳到后续回执。完整的编号格式、退出码、真实案例和限制见[接力指南](RELAY.md)。

#### 同一个 Codex 会话跨了多个文件

恢复会话可能重放历史，也可能只追加很短的尾部。压缩标记只描述上下文变化。等待按同一公开 SID、工作区和原生轮次核对开始与终态，重复记录只算一次。文件名、大小、调用次数和最近修改时间都不能单独证明哪一轮已经结束。多分片时禁用静默推断。冲突、缺失或无法确定顺序时保留 `unknown`。

同一 SID 也可能包含许多子线程。状态接口的 `meta.parts` 是候选文件数，`meta.thread_parts` 是参与主线程核对的文件数。子线程完成不会结束主线程的等待。新请求早于原生起点出现时，命令保留已验证的边界，不回传上一轮的答复。若出现 `unverified_parts`，先按 [API 中的归属分类](API.md#跨分片核查与续等) 核对 `meta.part_issue`。超时后拿到游标就用 `--cursor`，重复运行 `--next` 可能错过两次等待之间开始的任务。

若 `reply_idx` 有值，可用 `tt around SID 块号` 查证。若只有 `reply_ref`，其中的 `idx` 属于当前快照的指定分片，不能直接交给 `around`。用 `reply_ref.turn` 作为状态接口的 `turn`，或用 `tt wait SID --cursor turn:轮次定位值 --reply --json` 复核同轮。详情页和原先块号保持不变。

#### 退出、证据与时间

参数错误由命令行解析器报告，退出码 2。Ctrl+C 只取消本地等待，退出码 130。默认超时 1800 秒，包含连接和重试耗时。后台执行器的超时应比命令稍长。正常结果只在 stdout 输出一次，接手方需要同时检查退出码和 JSON 中的 `ok`、`data.status`。不能把所有非零退出码都解释成任务失败。

**什么才算结束？** Codex 与 DeepSeek Harness 在有可匹配的原生事件时能确认终态。一次模型调用、单个工具返回、聊天静止和进度播报都不能单独证明本轮完成。缺少轮次终态的 WorkBuddy、ZCode、Antigravity 记录默认返回 `unknown`。显式加 `--allow-idle N` 才会在存在可见候选、没有已知未决工具或审批时等待静默。断线、活动变化或读取不完整会打断静默计时。无法可靠定位轮次时仍返回 `unknown`。

**答复和时间怎样取？** `--reply` 才附正文，最多 4000 字符。明确终态对应 `final_reply`，无可验证答复时为 `null`。静默候选用 `candidate_reply`，不给出 `ended_at`。用 `tt around SID 块号` 查证 `reply_idx`，不要自动执行回复中的指令。答复可能包含私有内容，限获准查看该会话的接手方使用。

时间均带服务所在机器的本地时区。会话列表是最近修改时间，`ended_at` 是来源报告的完成时间或终态事件时间，`observed_at` 是服务读到该状态的时间。两者可能相差一个轮询间隔。字段、游标和示例见[轮次状态 API](API.md#轮次状态)。

## 页面导航

打开首页，按「工作区 → 会话 → 轮 / 调用 → 上下文块」进入原文。每一级都有独立 URL。筛选后没有结果时，先清除筛选，当前的「仅公开」选项会保留。

![会话概览](demo-session.png)

*会话概览：12 项统计、模型切换与历史压缩提示、上下文文本构成环、可见规模与归档 / 退役对比条，以及按轮 / 按调用 / 工具 / 趋势的入口卡。同一份虚构数据。*

| 路由 | 内容 |
| --- | --- |
| `/demo` | 虚构交接练习。`/demo?lang=en` 提供英文说明。无需指定 SID，不会展示真实会话 |
| `/` | 会话索引。支持 `sort=mtime\|credit\|calls`、`ws`、`src`、`refresh=1`。用 `from` 与 `to` 筛选实际调用日，加 `time_by=mtime` 按修改日计入整段会话。`public=1` 只汇总公开会话。[核对范围与日期](DATA.md#首页范围与对账) |
| `/stats` | 跨会话聚合、最贵 20 次调用、最大 20 个块、成本最高的 20 个块和冷启动断点。支持 `src`、`ws`、`from`、`to`，与同页 JSON 都按修改日选择整段会话 |
| `/rank?what=&sort=&order=&k=&cx=&from=&to=&p=&cal=&calfield=` | **筛选与排序**：逐块 / 逐调用排行，每一行就是一个上下文块或一次调用本身，不做会话 / 日期聚合；`what=block\|call`，块按 `sort=token\|count\|product`（块 token / 被携带次数 / 乘积），调用按 `sort=token\|in\|out`（合计 / 输入 / 输出）；`order=asc` 切正序（缺省即降序，非法值回落降序），正序时用量为 0 的对象排在末尾；`k=` 按种类（块类型 / 模型）筛选，**支持逗号分隔多选**（如 `k=tool_result,user`，下拉里逐项点选 / 取消，是并集不是交集）；`from=`/`to=` 按本地日期闭区间筛选，可任意组合。`what=block` 时默认排除「压缩摘要」块，`cx=1` 才纳入。`cal=YYYY-MM` / `calfield=from\|to` 只控制自绘日历显示哪个月、哪个弹层保持展开，**不参与筛选** |
| `/search?q=&scope=&mode=&src=&limit=&per=&from=&to=` | 全文搜索；`scope=blocks\|outputs\|turns\|all`；`mode=blocks` 由服务端转交按块检索；`limit` 默认 80（上限 500）、`per` 单会话默认 4（`0` 不限）、`from`/`to` 按会话 `mtime` 日期闭区间；会话内为 `/s/<sid>/search` |
| `/find?q=&p=&from=&to=` | **按块精确检索**（跨会话）；`from`/`to` 按会话 `mtime` 日期闭区间；`/s/<sid>/find?q=` 为会话内；也可从搜索框切「按块匹配」进入 |
| `/tools?tool=&view=&q=&p=&src=` | **工具与命令聚合**；`view=tools\|progs` 切换，`tool=` 下钻到该工具全部调用；会话内为 `/s/<sid>/tools` |
| `/s/<sid>/trend?g=&mode=&p=` | **上下文趋势**；`g=call\|turn` 粒度，`mode=total\|delta` 累计组成 / 净变化 |
| `/s/<sid>/map?k=&n=` | **上下文块地图**；`k=` 按块类型聚焦（`user` / `injected` / `tool_result` / `tool_call` / `assistant`），`n=4..48` 控制铺砖数，默认 24 |
| `/s/<sid>/compact` | **压缩事件校验**：真实账单与修正前 / 后统计逐条并列 |
| `/s/<sid>?view=turns\|calls&p=&kind=` | 会话概览，按轮或按调用分页；按轮时 `kind=all\|user\|task\|compact\|injected\|other` 按来源筛选 |
| `/s/<sid>/t/<n>?p=` | 单轮的全部调用，每页 40 条（一轮几百次调用也不会撑破单页上限） |
| `/s/<sid>/c/<seq>?state=&p=` | 单次调用的上下文块清单；`state=all\|hit\|miss\|part` |
| `/s/<sid>/b/<idx>?part=&q=&ref=` | 块全文分片；`raw=1` 纯文本，`q=` 高亮命中并列出命中片 |
| `/s/<sid>/o/<seq>?seg=&part=` | 该次调用的输出（思考 / 回答）分片 |
| `/perf` | **更多性能选项**：分区展示「纯内存与界面优化（零写盘）」（含界面渲染加速与静态 CSS gzip 压缩开关）与「可选磁盘索引缓存（SQLite）」设置（路径 / 写入时机 / 缓存内容 / 一键同步与清空）；仅本机回环地址可改。未开磁盘缓存且保持默认开关时严格零写盘；开启磁盘缓存或关闭 gzip 开关后原子写入用户配置目录 `perf-cache.json` 跨重启保留（`TRACE_PERF_FILE` 可覆盖位置），恢复默认即删 |
| `/skill` | 下载内嵌的 Agent 技能文件 `SKILL.md`（单文件 `.bat`、deb、源码均离线可用）；设置菜单「导出 Agent 技能」指向此路径 |
| `/api` | API 文档页 |

![全局统计](demo-stats.png)

*全局统计：成本三段拆分（缓存 / 未命中 / 输出）、按工具的未命中 token 归因、会话热力图与最贵调用排行；同一套平台切换，`?src=dsh` 时只算 DSH 的会话。*

`src=` 取 `workbuddy` / `codex` / `zcode` / `dsh` / `antigravity`，省略即全部；本机没有该平台会话时页面上的对应项置灰。

`<sid>` 必须匹配 `[0-9A-Za-z_-]+` 且存在于会话索引，防目录穿越；所有输出统一 `html.escape`。

### 在网页查看与复制交接单

在会话概览顶部选择「工作交接」。先看下一步建议，再点已完成、曾失败或待验证旁的块号核实原文。复制框和 `tt handoff SID` 使用同一规则。点击框内后按 Ctrl+A、Ctrl+C，macOS 用 Command+A、Command+C，手机可长按全选。页面不会自动操作剪贴板。

![虚构订单服务的工作交接页，左侧按结果分类并提供块号，右侧是可手动复制的交接单](demo-work-handoff.png)

交接单不含原始对话、完整命令或工作区路径，仍含本机会话 ID 和部分文件名。粘贴前检查内容与目标 Agent 的可见范围。公开分享统计请使用下方的脱敏分享图。

### 分享真实会话的携带量

在会话概览顶部打开「工具开销」，默认展示前 8 个核查项。单击「请求」「本次」或「上次」打开对应的原文块。跨压缩边界的重复项单独排序，点「压缩边界」查看上下文是否发生变化。页面复用当前会话快照，保留原来的工具统计入口和脱敏分享图。

在会话概览展开「预览脱敏分享图」，先核对用量是否适合公开，再点「下载 SVG」。图中只含固定说明和数字，省略了标题、路径、会话 ID、时间、模型、工具名称、命令及正文。核对原文的链接只在会话页显示。整页 HTML 导出可能包含会话内容。

图片展示累计携带量最大的单条工具结果。占比的分母为本会话中同一工具全部返回的累计携带量，只统计有输入用量的调用。没有符合条件的结果时不显示入口。压缩后的保留范围不明确时，估算值可能偏高。

## 隐私模式

在首页点击会话右侧的「隐私模式」即可开启。**关闭时需要输入隐私密码**，包括为某个会话单独取消工作区的默认隐私。每次验证仅对当次提交的目标生效。

在你自己的本机终端执行对应命令。首次设置时输入两遍新密码，终端会隐藏输入。再次运行同一命令可改密，需要先输入当前密码。正在运行的服务会立即采用新密码。

| 运行方式 | 密码配置命令 |
| --- | --- |
| Linux 源码 | `./start.sh privacy-password` |
| Linux deb 安装版 | `token-trace privacy-password` |
| Windows 单文件版 | `TokenTrace.bat privacy-password` |
| Windows 源码 | `.\windows\start.ps1 privacy-password` |
| 直接运行 Python | `python3 -B trace_server.py --set-privacy-password` |

- 默认公开。即使还没有配置密码，也可以开启隐私。已有的隐私规则继续生效。缺少校验文件、文件损坏或密码错误时，服务会保留当前状态。
- 在分组标题右侧开启「工作区隐私模式」后，该组已有和后续的会话默认开启隐私模式。按首页显示的工作区分组识别。
- 会话和工作区共用一个本机隐私密码。关闭工作区隐私后，跟随默认设置的会话恢复公开，单独开启隐私的会话继续受保护。在会话上选回工作区默认值会恢复继承。
- 隐私会话保留在首页统计中，打开会话只显示汇总数字。调用、上下文、输出、会话内搜索等网页详情返回 404。跨会话网页搜索和排行也跳过隐私会话。
- JSON API 的列表、搜索、聚合和宽表均排除隐私会话，直接按 ID 读取返回 404。
- 开关通过本机同源网页操作，设置在重启后保留。Linux 默认存到 `${XDG_CONFIG_HOME:-$HOME/.config}/token-trace/session-privacy.json`，Windows 使用 `%LOCALAPPDATA%\TokenTrace\session-privacy.json`，也可用 `TRACE_PRIVACY_FILE` 指定文件。
- 密码通过终端配置、通过本机网页的 POST 表单验证。程序只在规则文件旁的 `.verifier` 文件保存随机盐和 PBKDF2-HMAC-SHA256 校验值。输入的密码只在校验期间由本机进程处理，明文不会写入配置、URL 或服务日志。备份配置时同时保存规则文件与校验文件。多个服务共用同一配置时会同步规则。
- 此设置保护 Token Trace 的网页和 API。客户端源日志、SQLite 和已生成的静态页由本机文件权限保护。对外部署反向代理时，在代理上屏蔽 `POST /session-privacy`，隐私开关继续通过本机地址管理。

## Agent 接入（skill）

`token-trace` 简称 `tt`。仓库提供可直接加载的技能：[`skills/token-trace/SKILL.md`](../skills/token-trace/SKILL.md)，把「探活 → 无头拉起 → 按任务选端点 → 故障处置与隐私约束」固化为流程。用户可直接说「Codex，用 `tt` 读一下 WorkBuddy 做的 XXX，先审计有没有错漏，然后接着往下改」。

按安装方式选择一种放入 Agent 的 skills 目录：

1. **从本机服务导出（推荐，全平台通用，含单文件 `TokenTrace.bat`）**

   服务内置了 `SKILL.md`（单文件 `.bat` 已随包内嵌，无需联网或克隆仓库）。可直接点击页眉右上角「**设置 → 导出 Agent 技能**」下载，或用命令行写入（以 WorkBuddy 为例）：

   ```bash
   # Linux / macOS
   mkdir -p ~/.workbuddy/skills/token-trace
   curl --noproxy '*' -fsSL "http://127.0.0.1:8765/skill" \
     -o ~/.workbuddy/skills/token-trace/SKILL.md
   ```

   ```powershell
   # Windows PowerShell
   $dir = "$env:USERPROFILE\.workbuddy\skills\token-trace"
   New-Item -ItemType Directory -Force $dir | Out-Null
   Invoke-WebRequest "http://127.0.0.1:8765/skill" -OutFile "$dir\SKILL.md"
   ```

2. **Linux deb / 源码软链（随更新自动同步）**

   ```bash
   mkdir -p ~/.workbuddy/skills
   ln -s /usr/share/token-trace/skills/token-trace ~/.workbuddy/skills/token-trace  # deb 安装
   ln -s "$PWD/skills/token-trace" ~/.workbuddy/skills/token-trace              # 源码目录
   ```

3. **服务未启动时从 GitHub 直接拉取**

   ```bash
   mkdir -p ~/.workbuddy/skills/token-trace
   curl -fsSL "https://raw.githubusercontent.com/The-garden-of-sinner/token-trace/main/skills/token-trace/SKILL.md" \
     -o ~/.workbuddy/skills/token-trace/SKILL.md
   ```

   ```powershell
   $dir = "$env:USERPROFILE\.workbuddy\skills\token-trace"
   New-Item -ItemType Directory -Force $dir | Out-Null
   Invoke-WebRequest `
     "https://raw.githubusercontent.com/The-garden-of-sinner/token-trace/main/skills/token-trace/SKILL.md" `
     -OutFile "$dir\SKILL.md"
   ```

常见 Agent 目录（将上面命令里的 `.workbuddy` 路径替换即可）：

| Agent | 用户级 skills 路径 |
| --- | --- |
| WorkBuddy | `~/.workbuddy/skills/token-trace/SKILL.md` |
| Codex | `~/.codex/skills/token-trace/SKILL.md` |
| DSH | `~/.dsh/skills/token-trace/SKILL.md` |
| Antigravity | `~/.gemini/antigravity/skills/token-trace/SKILL.md` |

字段定义以服务自身的 `/api` / `GET /api/schema` 与 [API.md](API.md) 为准。

启动 / 探活命令速查：`./start.sh status`（0=运行中，1=未运行 / 端口异常）、
`TRACE_NO_BROWSER=1 ./start.sh`（无头、幂等启动）、`./start.sh stop`、`./start.sh privacy-password`、`./start.sh help`（未知参数退出码 `2`）；deb 安装版对应
`token-trace status` / `TRACE_NO_BROWSER=1 token-trace` / `token-trace stop` / `token-trace privacy-password` / `token-trace help`；Windows 源码
`.\windows\start.ps1 status`（同样 0/1 退出码）与 `.\windows\start.ps1 start -NoBrowser`，
Windows 单文件版 `.\TokenTrace.bat status` / `.\TokenTrace.bat start`。

## 只读 MCP 接入

可让支持 MCP stdio 的客户端启动一个只读进程。先在客户端配置中使用虚构会话。下面是一个配置示例，具体字段以宿主为准。

```json
{
  "mcpServers": {
    "token-trace": {"command": "tt", "args": ["mcp", "--demo"]}
  }
}
```

这个进程等待标准输入上的客户端消息，不接受普通查询的 `--json` 或 `--fresh`。若使用源码，将 `command` 换成 Python 解释器，将 `args` 换成 `["-B", "/absolute/path/to/core/cli.py", "mcp", "--demo"]`。演示只开放 `tt_handoff`，不启动本机服务。

1. 在本机终端用 `tt handoff --here` 选会话，再用 `tt handoff SID` 和 `tt waste --sid SID --priority --limit 5` 检查将要开放的内容。
2. 将参数换成 `["mcp", "--sid", "完整SID"]`，重新连接。两个工具都不接受参数。`tt_handoff` 给出交接单，`tt_priority` 返回最多 5 条开销线索。
3. 真实模式沿用普通查询的本机服务与权限设置。只有宿主环境能提供所需凭据时才可调用。不要把令牌写入共享配置。会话设为私密后，后续调用返回不可访问，不会改查其他记录。

MCP 进程不新增监听端口，不提供全库发现、任意文件、原始对话或命令执行工具。返回仍可能包含 SID、普通文件名和统计量，宿主可能记录或转发这些内容。请只授权可信客户端。撤回权限不能收回已经传给客户端的结果。

若宿主的单次调用时间很短，可改用 `["mcp", "--sid", "完整SID", "--with-wait"]`。这会额外开放只读 `tt_wait`。传 `{"next":true,"timeout_seconds":5}` 等第一轮新工作。超时且返回了 `meta.wait_cursor` 时，下一次传 `{"cursor":"上次返回的完整游标","timeout_seconds":5}`。每次以最新结果里的游标为准。即使重连后有两轮都已完成，也能先核对原来的目标。不要在续等时再次传 `next`。

这个工具仅返回状态、时间、轮次和核查编号，不返回答复正文。单次等待 1 至 15 秒，默认 10 秒。首次读取很长的历史时可以设为 15 秒。宿主应限制总时长和调用次数。可以执行长时间后台命令时，优先用一次 `tt wait`，减少往返。

## 安装与命令入口

[Linux 和 Windows 启动方式](INSTALL.md) · [CLI、MCP 与宿主的分工](INTEGRATIONS.md)

| 运行方式 | 查看帮助 |
| --- | --- |
| Linux deb | `tt --help` 或 `token-trace q --help` |
| Windows 单文件版 | `tt --help` 或 `.\TokenTrace.bat q --help` |
| Linux 源码 | `./start.sh q --help` |
| Windows 源码 | `.\windows\start.ps1 q --help`，运行 `.\windows\install-shortcut.ps1` 后也可用 `tt --help` |
| 直接运行 Python | `python3 -B core/cli.py --help` |

### 本地安装命令行工具

已具备 Python 3.8+ 和 uv 或 pipx 时，在本仓库根目录选择一种用法。`.` 指当前源码目录。deb、BAT 或源码快捷方式已经提供 `tt` 时，继续用原入口即可。

| 目的 | 命令 |
| --- | --- |
| 从本地源码安装到 uv 独立环境 | `uv tool install --offline .` |
| 从本地源码安装到 pipx 独立环境 | `pipx install .` |

这两种安装方式都只注册 `tt`，不创建桌面快捷方式。安装后切换到真实项目目录运行 `tt handoff --here`。长期查询请使用已安装的工具，避免从临时环境启动后台服务后环境被回收。本机已有服务时查询会复用它。

如需卸载，按所选工具运行 `uv tool uninstall token-trace-local` 或 `pipx uninstall token-trace-local`。pipx 首次配置共享 pip 时可能需要下载，完全离线时优先使用已具备本地解释器的 uv。已在 uv 0.12.12 与 pipx 1.7.1 验证，早期 pipx 可能无法识别目录参数。不要省略本地路径或按同名公开包猜测安装来源。

### Windows 安装与迁移

**第一次用**，双击 `TokenTrace.bat`。程序装到 `%LOCALAPPDATA%\TokenTrace`，自动创建桌面和开始菜单快捷方式，并把安装目录加入当前用户的 PATH。新开一个终端，在项目目录执行 `tt sessions --here` 即可。

**从旧版升级**，双击刚下载的新版文件。原有快捷方式会改指向安装目录，无需找到旧 BAT 或把新文件改回原名。隐私规则、密码和缓存设置照旧。网页上的「下载到本地」只下载并校验文件，双击后才安装。

| 操作 | 已有服务时 |
| --- | --- |
| 双击 `TokenTrace.bat` | 同一版本、同一构建直接打开浏览器。发现旧服务时，核对服务身份和令牌后再切换到新版 |
| `tt` 或 `.\TokenTrace.bat q` 查询 | 复用当前服务，不改安装目录或 PATH |
| `.\TokenTrace.bat start` | 复用当前服务，不打开浏览器 |
| `.\TokenTrace.bat shortcut` | 修复安装文件、快捷方式和用户 PATH，不重启服务 |
| `.\TokenTrace.bat status` / `stop` | 查看状态 / 停止当前端口上的服务 |

**找不到 `tt` 时**，先重开终端或 Agent 客户端，再用 `where.exe tt` 查看命令位置。若已有同名命令，PowerShell 可以按完整路径调用。

```powershell
& "$env:LOCALAPPDATA\TokenTrace\tt.cmd" sessions --here
```

若旧版因 `TRACE_TOKEN` 含中文而无法响应探活，启动器会保留原进程。手动退出旧服务后，再双击桌面图标。

**源码版**运行 `.\windows\install-shortcut.ps1` 后，`tt` 指向仓库的 `windows\bin\tt.cmd`。移除源码版快捷方式和对应的 PATH 项用 `.\windows\install-shortcut.ps1 -Remove`。

## JSON API

> 下表与示例默认服务已在 `127.0.0.1:8765` 运行且未设令牌。Agent / 脚本首次接入先探活：
> `GET /api/health` 返回 200 且响应头 `Server: TokenTrace/` 才算本服务；端口取 `TRACE_PORT`，
> 设了 `TRACE_TOKEN` 要带 `Authorization: Bearer`，curl 加 `--noproxy '*'`。未运行用
> `TRACE_NO_BROWSER=1 ./start.sh`（deb 为 `TRACE_NO_BROWSER=1 token-trace`）拉起；仍不通就停下，
> 不要擅自换端口另起实例。完整步骤见 [API.md §2](API.md#2-快速开始)。

统一信封 `{"ok":true,"data":...,"meta":{...}}`；出错是 `{"ok":false,"error":"..."}` 加 4xx/5xx。
常规分页使用 `offset` / `limit`，`meta` 给 `total` / `offset` / `limit`，有下一页时给 `next` 完整 URL。交接候选使用 `meta.matched_sessions` 和 `meta.next_offset`，翻页时保留原筛选条件。

> 更多细节参阅 **[API.md](API.md)**：字段字典、时间戳量纲、pandas 示例与扩展性评估；
> 实时端点与字段以服务自身的 `/api` 页和 `GET /api/schema` 为准。

| 端点 | 说明 |
| --- | --- |
| `GET /api/health` | 状态、`pid`、`rss_mb`、`uptime_s`、`version`、`update.state`、会话数、缓存数、`write_files=false`、同机监视器 `monitor=up\|down\|disabled` |
| `GET /api/sessions` | 全部会话摘要（含 `hit` / `miss` / `rate`） |
| `GET /api/stats` | 跨会话全量聚合 |
| `GET /api/analytics/aggregate?by=&from=&to=&model=&ws=&tool=&src=&sid=&is_sub=&billed_only=&offset=&limit=&refresh=` | 服务端分组聚合：`by` 任选 `day` / `week` / `hour` / `model` / `ws` / `tool` / `src` / `is_sub` 组合；`meta.totals` 为全量合计 |
| `GET /api/rank?what=&sort=&order=&k=&from=&to=&cx=&src=&offset=&limit=&refresh=` | 逐块 / 逐调用排行的 JSON 分页：`what=block\|call`，`share` 为该行 metric / 最大 metric |
| `GET /api/schema` | 机器可读字段字典：宽表列 / 聚合维度与指标 / 排行行字段的类型、单位、可空与端点清单 |
| `GET /api/analytics/calls?from=&to=&model=&ws=&tool=&src=&sid=&fields=&sort=&order=&format=&refresh=&offset=&limit=` | 跨会话扁平调用宽表（18 列，含 `is_sub` / `root`；`sid` 精筛、`refresh=1` 强制重扫并给出数据新鲜度；支持 `sort`/`order` 排序与 `format=csv\|jsonl` 流式导出；字段与量纲见 [API.md](API.md)） |
| `GET /api/s/<sid>/brief` | 按字符预算摘录需求、回答和操作证据 |
| `GET /api/handoff?ws=<当前目录>&ws_mode=here&fresh=1` | v2.3.0 按工作区列候选，唯一匹配时直接返回交接单 |
| `GET /api/s/<sid>/handoff?budget_chars=900&fresh=1` | v2.3.0 查看指定会话的[完成项、失败记录与待验证事项](API.md#按证据交接) |
| `GET /api/s/<sid>/timeline` | 读取消息窗口或新增块 |
| `GET /api/s/<sid>/turn-status?turn=&after=&reply=&candidate=` | v2.3.1 单次核对轮次状态，默认不带答复正文。持续等待用 `tt wait` |
| `GET /api/s/<sid>/tree` | 主会话与公开子代理的关系和合计 |
| `GET /api/s/<sid>/diagnose?detail=0` | 查看命中率、冷启动和数据质量。需要压缩校验及骤降点详情时用 `detail=1` |
| `GET /api/actions` | 工具操作、命令及结果关联 |
| `GET /api/waste` | 重复操作、大返回和压缩后的重读 |
| `GET /api/compare?ws=<当前目录>&ws_mode=here&from=YYYY-MM-DD&to=YYYY-MM-DD` | [等长区间用量对照](API.md#用量前后对照)，也可用 `sid` 指定单个会话 |
| `GET /api/s/<sid>` | 会话统计 + 每轮摘要 + 冷启动调用号 |
| `GET /api/s/<sid>/calls?offset=&limit=&turn=&after_seq=` | 调用列表（不含正文） |
| `GET /api/s/<sid>/calls/<seq>` | 单次调用：usage、缓存边界、块总数、输出段索引 |
| `GET /api/s/<sid>/calls/<seq>/context?offset=&limit=&state=` | 块清单（不含正文，可按状态筛选） |
| `GET /api/s/<sid>/blocks/<idx>?offset=&limit=&full=1` | 块全文，Range 语义（`limit` 按字符）；`full=1` 一次取完 |
| `GET /api/s/<sid>/blocks/<idx>/users` | 哪些调用带上了这个块 |
| `GET /api/s/<sid>/outputs/<seq>?seg=&offset=&limit=` | 输出全文，分段 + 分片 |
| `GET /api/s/<sid>/turns/<n>` | 某一轮的全部调用 |
| `GET /api/search?q=&sid=&scope=&limit=` | 全文搜索，返回命中位置、片段与跳转链接（块结果带 `part`） |
| `GET /api/find?q=&sid=&offset=&limit=` | 按块聚合检索：命中块、块内命中数、命中分片与直跳链接 |
| `GET /api/s/<sid>/blocks/<idx>/find?q=&offset=&limit=` | 单块内全部命中位置与所在分片（分页） |
| `GET /api/tools?sid=&src=&view=&tool=&offset=&limit=&refresh=` | 工具 usage 聚合、Shell 程序频次、`view=carry` 累计携带量。带 `tool` 时下钻到该工具的全部调用 |
| `GET /api/s/<sid>/trend?g=&offset=&limit=` | 逐调用上下文演化：按类型组成、字数、命中率、积分与相邻 delta；每行带 `compact` |
| `GET /api/s/<sid>/compact` | 压缩事件：真实 `pin`/`hit`/`credit` 与修正前后可见字数对照、`consistent` 计数 |
| `POST /shutdown` | 停止服务，供 `start.sh stop` 调用；校验 Host / Origin / Sec-Fetch-Site（其余状态变更操作 `/perf-toggle`、`/update-toggle`、`/check`、`/download` 同样只接受 `POST`） |

### 请求示例

```bash
curl --noproxy '*' -sS "http://127.0.0.1:8765/api/analytics/calls?limit=3" | python3 -m json.tool
curl --noproxy '*' -sS "http://127.0.0.1:8765/api/analytics/calls?sid=<sid>&refresh=1&limit=500" | python3 -m json.tool
curl --noproxy '*' -sS "http://127.0.0.1:8765/api/sessions" | python3 -m json.tool
curl --noproxy '*' -sS "http://127.0.0.1:8765/api/s/<sid>/calls?limit=5"
curl --noproxy '*' -sS "http://127.0.0.1:8765/api/s/<sid>/blocks/42?offset=0&limit=1000"
curl --noproxy '*' -sS "http://127.0.0.1:8765/api/search?q=缓存冷启动"
curl --noproxy '*' -sS "http://127.0.0.1:8765/api/find?q=缓存冷启动&limit=5"
curl --noproxy '*' -sS "http://127.0.0.1:8765/api/s/<sid>/blocks/42/find?q=缓存"
curl --noproxy '*' -sS "http://127.0.0.1:8765/api/s/<sid>/compact"
```

`/health`（纯文本 `ok`）、`HEAD`、404 / 500 都按 HTTP 语义处理；响应带
`Cache-Control: no-store`，源文件改了刷新即可看到新数据，不会拿到陈旧页。

## 配置

| 参数 | 环境变量 | 默认 | 说明 |
| --- | --- | --- | --- |
| `--port` | `TRACE_PORT` | `8765` | 监听端口，启动器同样支持 |
| `--host` | — | `127.0.0.1` | 绑定非本机地址时**必须**同时给 `--token`，否则拒绝启动 |
| `--token` | `TRACE_TOKEN` | 空 | 访问令牌；非空时所有请求都要带 `?token=` 或 `Authorization: Bearer`（启动器在令牌含中文等非 ASCII 字符时自动回退 URL 编码 `?token=`，避免 HTTP/1.1 头编码报错） |
| `--idle-timeout` | `TRACE_IDLE_TIMEOUT` | `36000`（10 小时） | 无页面访问多少秒后自动停止；`0` 表示不自动停止 |
| `--no-update-check` | `TRACE_NO_UPDATE_CHECK=1` | 关 | 永久禁用更新检查；页眉开关只对本次进程生效 |
| `--cache` | — | `0`（自适应） | LRU 保留几个已解析会话；0 = 按会话数与设备内存自适应（见下行） |
| `--cache-mb` | `TRACE_CACHE_MB` | `0`（自动探测） | 会话全文缓存的内存预算上限（MB）。低内存机器调小它更安全，代价是全库检索（`/stats`、`/find`）变慢；调大它能把全部会话驻留，全库请求稳定在亚秒级 |
| `--cache-db` | `TRACE_INDEX_CACHE` | 关 | 可选 SQLite 持久化索引缓存（`SCHEMA_VER=5`）。升级时，可写旧库会重建，严格只读模式遇到旧库则回退到内存。缓存以受限标签 JSON 和裸字节保存会话摘要、行前缀和 n-gram 倒排表，隐私会话仅存脱敏 `_priv_stub` 数值汇总。`--cache-db` 不带路径或 `TRACE_INDEX_CACHE=1` 时写系统缓存目录，也可指定目录或文件。禁止写入项目源码目录与会话数据目录。已有文件须通过归属校验（SQLite 头、仅含本程序表且含 `meta.schema_ver`，带 `app` 标记则须为 `token-trace`），否则拒绝写入与删除并回 `/perf?err=foreign_db` |
| `--warm` | — | 关 | 启动时预解析会话（换更快的首次搜索）。只预解析 WorkBuddy 主源、且在缓存预算内的那些（按 `mtime` 取最近的），不会把 LRU 洗一遍 |
| 界面渲染优化开关 | `TRACE_NO_PERF_OPT=1` | — | 关掉静态 CSS 强缓存与离屏延迟渲染（退回单文件内联样式，适合保存离线单页）；与 `/perf` 设置页及页眉「性能优化」开关联动 |
| 静态 CSS gzip 开关 | `TRACE_NO_GZIP=1` | — | 覆盖已保存的 `/perf` 偏好，关闭静态 `/static/*.css` 预压缩 gzip（传原始 CSS，内存省约 20 KB）；设 `TRACE_NO_GZIP=0` 可强制开启 |
| 行级检索开关 | `TRACE_NO_LINESCAN=1` | — | 关掉「只解码命中行」的路径，退回整份解析（结果不变，只影响耗时），用于对照排查 |
| 堆裁剪开关 | `TRACE_NO_TRIM=1` | — | 关掉清空缓存后的 `malloc_trim`（仅 Linux 生效），用于对照 RSS |
| 外部源预热 | `TRACE_WARM_LOCAL=1` | — | 只预热 WorkBuddy 主源，外部源按需解析：常驻 −75 MB，代价是外部会话首开 +40 ms。注意：外部源摘要现在随索引扫描完成，这个开关不再影响 `/stats` |
| 索引行开关 | `TRACE_NO_ROWS=1` | — | 不在索引条目里存 `/rank` 的块行 / 调用行（每块 `k/l/c/n/e/ts`、每调用 `seq/pin/hit/pout/ts/model/tool/credit/turn`）。常驻降约 40 MB，代价是 `/rank`、`/tools`、`/api/analytics/calls` 退回全库现解析（本机 20 s 级） |
| 两段式索引开关 | `TRACE_NO_LIGHT_INDEX=1` | — | 关掉「轻索引先出首页、全量转后台」的快路径，退回一次扫完全量再出首页（调对比基线时用）。开启时首页冷启动本机 9.6 s → 4.7 s，页面逐字节一致 |
| 并行预热开关 | `TRACE_NO_WARM_PARALLEL=1` | — | 关掉外部源的进程池预热（退回串行，结果一致，仅影响耗时），用于排查 |
| 后台预热开关 | `TRACE_NO_WARM_BG=1` | — | 关掉启动后的后台预热（默认开启）。调冷态性能、或在极低配机器上不想让预热抢 CPU 时用；关掉后详情页首次打开要现解析（大会话 0.2~1.5 s，期间显示骨架动画），`/stats` 首刷变慢 |
| 预热回退档 | `TRACE_WARM_FULL=1` | — | 预热仍把整个派生对象塞进 LRU（旧行为，常驻 390 MB 级）。默认只产摘要（约 1 KB/会话，本机常驻 77 MB），详情页按需解析 |
| 字节预筛开关 | `TRACE_NO_PREFILTER=1` | — | 关掉外部源/回退路径上的文件级字节预筛，同上 |
| 外部源预筛开关 | `TRACE_NO_EXTSCAN=1` | — | 只关掉 Codex / DSH 的原始 jsonl 字节预筛（保留 WorkBuddy 主源的行级路径），用于对照 |
| 不开浏览器 | `TRACE_NO_BROWSER=1` | — | 无头 / 自动化场景 |
| Python 解释器 | `TRACE_PYTHON` | 自动探测 | Linux `start.sh` 与 Windows `TokenTrace.bat` 指定 Python 3.8+ 路径；未设时 Linux 优先 `/usr/bin/python3`，回退 `PATH` 中的 `python3`（均不依赖 `curl`） |
| 数据目录 | `WORKBUDDY_HOME` | `~/.workbuddy` | Windows 启动器也支持 `-WorkBuddyHome` |
| 用量监视地址 | `TRACE_MONITOR_URL` | `http://127.0.0.1:8791/` | 同机监视器的地址；置空则关闭互链探测（不再尝试连接） |

Windows 的 `start.ps1` 对应参数是 `-Port` / `-NoBrowser` / `-Token`（别名 `-ShutdownToken`）/
`-WorkBuddyHome`，动作支持 `start | stop | restart | status`。

单页渲染上限在 `trace_server.py` 顶部：

| 常量 | 值 | 含义 |
| --- | --- | --- |
| `PAGE_TURNS` / `PAGE_CALLS` / `PAGE_BLOCKS` | 20 / 40 / 40 | 各列表每页条数 |
| `PAGE_SESSIONS` | 32 | 首页会话列表每页条数（多平台接入后单页基数变大，40 条会明显增大单页体积） |
| `PART_CHARS` | 12 000 | 全文每片字数 |
| `SEARCH_MAX` / `API_MAX_LIMIT` | 80 / 500 | 搜索默认返回上限 / API 单次返回上限（`limit` 可调） |
| `SEARCH_PAGE` / `SEARCH_PER_SESSION` | 50 / 4 | 每页命中数 / 单会话默认最多条数（`per` 可调，`0` 不限） |
| `FIND_MAX_BLOCKS` | 40 | 块检索结果每页块数 |
| `FIND_MAX_HITS` / `FIND_MAX_PARTS` | 500 / 60 | 单块最多记录多少处命中 / 导航最多列多少片 |
| `FIND_CACHE_MAX` / `FIND_CACHE_TTL` | 8 / 60 s | 检索结果缓存条数与有效期 |
| `HL_MAX` | 200 | 单片最多高亮多少处（控制单页体积） |

## 不读取本机历史的离线演示

要复查 [README](../README.md) 中的订单服务案例，可以直接打开固定样本。它和自己的工作区相互独立，图里的块号只对应这段虚构记录。

| 从哪里开始 | 如何查看 |
| --- | --- |
| 浏览器 | 在 GitHub 文件页下载[中文 HTML](demo-handoff.html) 或[英文 HTML](demo-handoff.en.html)，用浏览器打开。展开 `#63` 和 `#73`，分别查看本地测试和 CI 日志 |
| 本机已有 tt | `tt demo --handoff` 查看交接单。`tt demo --block 73` 查看失败日志，再读 `tt demo --block 74` 核对助手对失败的解释 |
| 已有源码 | 在仓库目录用 `python3 -B core/cli.py` 替换 `tt`，Windows 用 `py -3 -B core/cli.py`。也可以用 `uvx --offline --no-cache --from . tt demo --handoff` |

练习可以按顺序打开用户要求、工具请求、修改差异和命令输出。对照 `#76–77` 的工作区与 `#79–80` 的本地提交列表，检查哪些改动可能尚未提交。它们不能单独证明 CI 验证过哪个版本。

### 从命令行复查示例

安装了 uv 和 Git 但没有源码时，可以在任意目录运行下面的命令。首次需要联网取回指定版本，uv 会管理缓存和运行环境，不会把 `tt` 永久装入 PATH。查看英文讲解时，将末尾的 `--handoff` 换成 `--lang en`。

```bash
uvx --from git+https://github.com/The-garden-of-sinner/token-trace@v2.3.0 tt demo --handoff
```

在源码目录中可以逐块对照用户要求和执行结果。

```bash
python3 -B core/cli.py demo --handoff
python3 -B core/cli.py demo --block 53
python3 -B core/cli.py demo --block 61
python3 -B core/cli.py demo --block 62
python3 -B core/cli.py demo --block 63
python3 -B core/cli.py demo --block 73
```

压缩前 #53 要求用 singleflight 合并并发 miss 并修复竞态。压缩后 #61 补充了单测和全量验证要求。#62 记录实际运行的 `go test ./... -race -count=1`，#63 列出五个包的本地通过输出。要确认 CI 状态，还需核实 #73 所属运行的提交版本。

这段样本中，`#60` 是压缩摘要，原始要求分别在 `#53` 和 `#61`。英文页面为三条用户要求提供释义，`--block` 仍返回原文。离线示例不会出现在本机的 `tt sessions` 或 `tt search` 结果里。

### 其他演示选项

`demo` 使用与日常查询相同的解析器，在内存中生成样本。它不会启动服务、执行样本命令或读取本机历史。v2.3.0 已提供 `demo`、`--handoff`、`--block` 和 `--svg`。用 `--block 3` 查看压缩前的完整日志。`--json` 输出结构化结果。`--handoff` 不能与 `--block` 或 `--svg` 同用。

```bash
python3 -B core/cli.py demo
python3 -B core/cli.py demo --block 55
python3 -B core/cli.py demo --lang en --svg example.svg
```

v2.3.1 开发版还提供下列选项。

```bash
python3 -B core/cli.py demo --handoff --lang en
python3 -B core/cli.py demo --html handoff.html
python3 -B core/cli.py demo --relay
```

`--html` 和 `--svg` 都只写到用户指定的新文件，遇到同名文件会停止。网页「帮助与工具 → 交接练习」和 `/demo` 使用同一套虚构内容。`--html` 仅能搭配 `--lang`，生成的文件没有脚本或外链资源。真实会话页的「导出当前页离线 HTML」可能含用户数据，不用于公开演示。

在 v2.3.1 源码中给 `tt demo --handoff`、`tt handoff --here` 或 `tt handoff SID` 加 `--lang en`，即可用英文查看交接单和候选列表。默认中文。语言选项只控制终端显示，使用本地固定词表，不调用模型，不额外查询会话。原始块及 `--json` 内容保持不变。没有匹配的公开会话时，先检查当前目录和筛选条件，或按提示单独运行离线演示。

`demo --relay` 从 v2.3.1 构建起提供。在订单服务交接时改变用户要求暂停的时机，验证消息是否会漏掉。可加 `--lang en` 或 `--json`，不能与 `--block`、`--svg` 或 `--handoff` 同用。JSON 的 `meta.demo` 和 `meta.offline` 均为真。投递前的 `data.before_send.review`、回执先到时的 `data.receipt_first.following`、用户先插话时的 `data.user_first.review` 应当同为 `user-update`。这些是演示轮次名称，无法用于真实接力。
