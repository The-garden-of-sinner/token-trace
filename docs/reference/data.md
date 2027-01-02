# 数据来源与口径

## 默认读取位置

`tt` 从已有的本机会话文件读取数据。下表中的环境变量可以指定各平台的数据根目录。平台未记录的工具输出或用量无法从助手回复中还原。

| 平台 | 默认根目录 | 主要记录 | 环境变量 |
| --- | --- | --- | --- |
| WorkBuddy | `~/.workbuddy/` | `projects/` 下的 JSONL 和 `workbuddy.db`，含调用、工具、压缩事件和积分 | `WORKBUDDY_HOME` |
| Codex | `~/.codex/` | `sessions/` 和 `archived_sessions/` 下的工具、用量和原生轮次 | `CODEX_HOME` |
| ZCode | `~/.zcode/` | `cli/db/db.sqlite` 和 `cli/rollout/`，含逐调用用量和工具记录 | `ZCODE_HOME` |
| DeepSeek Harness | `~/.dsh/` | `sessions/` 下的压缩事件流，含消息、轮次和用量 | `DSH_HOME` |
| Antigravity | `~/.gemini/antigravity/` | `conversations/` 和 `brain/` 下的会话数据库及可用的对话记录 | `AG_HOME` |
| OpenCode | `~/.local/share/opencode/`（Windows `%LOCALAPPDATA%\opencode`） | `opencode.db`（V2 `session_v2`/`session_message`/`session_part`，兼容 V1 `session`/`message`/`part`），仅白名单读取业务表，绝不访问 `account`/`credential`/`env_secret` | `OPENCODE_HOME`、`OPENCODE_DB` |

源文件只读。磁盘索引默认关闭，开启 `--cache-db` 时使用独立的 SQLite 文件。自动更新检查参见[服务参数](../guide/config.md#服务参数)。[API 字段字典](../api-detail/analytics.md#字段元数据)

## 各平台的统计口径

### Codex

`token_usage_record.usage` 记录本次调用的增量，`turn_token_usage` 和 `thread_token_usage` 记录累计用量。旧记录仅含 `event_msg/token_count` 时才按累计值差分。两种来源分开处理，避免重复计数。

恢复时可能在新 rollout 中重放历史，子线程 rollout 内也可能重放父线程的 `session_meta`，因此文件身份只取首条 `session_meta`。用量索引按根 `session_id` 分组保留全部物理分片（供 `codex_parts` 核验），主会话摘要的 `pin`/`calls`/`turns` 与详情主文件只从**主线程分片**合并，按 `(ts, pin, pout, model)` 去重；当组内存在主线程时，Guardian / `thread_spawn` 等子线程按各自线程 ID（`id`）独立输出为 `is_sub=1`、`root=父线程 ID` 的子会话（首页默认折叠挂载于父会话下，`/stats` 与费用总账仍计入全部子线程真实用量，避免漏算子线程未命中输入）。其中 `codex-guardian` 自动审查默认跳过 `deep` 摘要/Bloom 预建与跨会话 `search`/`find`（打开单条详情时按需解析，显式传 `sid` 或 `include_guardian=1` 时仍可检索，`/stats` 复用其 `light` 账单计数避免同步重解），`codex-subagent`（`thread_spawn`）则保留单遍 `cx_deep` 摘要与默认跨会话检索。根据 [SessionMeta](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/protocol.rs#L3418-L3420)，同一根会话下可以有多个不同 `id` 的线程。守候会先识别具体线程，再合并目标线程的原生轮次。旧记录缺少 `session_id` 时沿用 `id`。Codex `reasoning` 的 `encrypted_content` 为服务端密文，不进 `ctx`、不进 `out`、不入索引；解析时仅按字节级统计加密记录条数（`enc_reasoning_count`）与原始密文体积（`enc_reasoning_bytes`），`token_usage_record.usage.reasoning_output_tokens` 汇总为 `reasoning_tokens`（已包含在总输出 `pout` 中，不重复叠加）。仅非空的 `summary` 可见摘要作为无 `idx` 的思考摘要输出段（`label=思考摘要`）挂在对应调用的 `out` 上供 `/outputs` 查看与 `scope=all`/`outputs` 检索，不占 `ctx` 块号与字数；Codex 的 Bloom 与倒排 grams 按 `scope="blocks"` 写入，避免 `scope=all`/`outputs` 误剪枝思考摘要。WorkBuddy 压缩摘要块的 `k` 仍为 `user`（`--kind user` 可同时检索原请求与摘要），但在 `compose` 与趋势 `comp` 中计入 `injected` 而非真人 `user`。

### DeepSeek Harness

DSH 在每次写入时追加 zstd 帧。`ZSTD_decompressStream` 循环解码全部帧，避免遗漏后续消息。`assistant/message.data.usage` 中的 `inputTokens`、`cacheReadTokens` 与 `cacheWriteTokens` 之和计为输入 `pin`，`cacheReadTokens` 计为命中 `hit`，`outputTokens` 计为输出。模型取自 `message.source.model`，`delegationDepth > 0` 标记子代理。记录粒度为消息，无法进一步确定每个 surface 的用量。

**压缩记录**　Codex 的 `.jsonl.zst` 和 DSH 的 `.jsonl.zstd` 需独立于 `*.jsonl` 枚举。`sources/_zstd.py` 优先通过 ctypes 加载系统 libzstd，再尝试 `zstd` 命令、Python 3.14 标准库 `compression.zstd` 或环境已安装的 `zstandard`、`pyzstd`。Windows 可使用 `libzstd.dll` 或 `zstd.dll`。运行时无必装的第三方 Python 包。

### ZCode

样本中的 `message.sequence` 与 `part.sequence` 均为 0。可见块上限 `ctxN` 按 `part.time_created` 推进，包含同一毫秒完成的工具结果。分片的变更签名包含 `count(*)`、`max(rowid)` 和 `max(time_updated)`，旧库缺少更新列时使用前两项。

逐调用统计使用 `model_usage`，`turn_usage` 用于交叉校验。样本中两者输入量合计相差 0.006%。`system_prompts()` 可从 `~/.zcode/cli/rollout/model-io-*.jsonl` 补充 SQLite 中缺少的系统提示与工具定义。该样本覆盖 1287 次调用中的 170 次，去重后 4 种提示，平均约 8.5K 字、55 个工具。补充数据不参与逐调用统计。

### OpenCode

优先读取 V2 表结构（`session_v2` / `session_message` / `session_part` / `project`），并在 `session_part` 缺失时回退到 `session_message.data.content` 内联段；若库仅含旧版 V1 表（`session` / `message` / `part`），自动按 V1 口径只读解析。连接始终使用 `mode=ro`（兼容 WAL 并发读写），表名严格白名单，绝不读取同库中的 `account`、`credential`、`env_secret` 等凭据表；增量刷新综合监测主库与 `-wal`/`-shm` 签名及会话级消息行数、最大 `rowid` 与更新时间。

OpenCode 的 `tokens.input` 仅含未命中输入，因此折算为 `pin = input + cache.read + cache.write`、`hit = cache.read`、`pout = output`，思维链单独计入 `reasoning_tokens`（与 DSH 同口径，不重复叠加到 `pout`）。`session_v2` 聚合列可能包含未落盘到 `session_message` 的隐式工具调用（例如标题生成），逐调用统计只汇总 `assistant` 与 `compaction` 消息，不伪造缺失调用。`compaction` 消息写入摘要块并推进可见起点 `vf`（压缩口径 `visible_range`）；`idle` 消息的 `outcome`（`succeeded`/`failed`/`interrupted`）映射为原生轮次终态；`shell` 退出码取自 `metadata.exit`，同时校验 `state.status` 与 `metadata.error`（处理 `execute` 等完成态但标记失败的返回）。

### WorkBuddy

**模型归一化**　`scan_all()` 按 `providerData.model` 归一模型 ID，缺失时使用 `requestModelName`。例如 `DeepSeek-V4.1-Flash`、`Deepseek-V4.1-Flash` 与 `deepseek-v4.1-flash` 归入同一个模型。界面使用全库最常见的展示名。若整段会话均缺少 `providerData`，再读取 `sessions` 表中的名称。

单平台环图按每次调用的输入 token 归因。切换模型时各模型分别累计输入。会话列表显示按输入量加权的主模型。

**轮次与消息来源**　`build()` 将每条 `type=message, role=user` 记录计为一轮，包含用户输入、后台任务通知、压缩摘要和系统注入。`user_kind()` 根据 `isCompacted`、`isSummary`、`isMeta`、`startsNewUserRequest` 和 XML 标签分类。`t["q"]` 保存前 120 字，`t["disp"]` 用于列表展示。`scope=turns` 按轮号 `idx` 关联原始提问。

**轮次终态**　新版 WorkBuddy 写入的 `acp-terminal-state` 通过 `requestId` 与用户/助手消息的 `providerData.conversationRequestId` 对应，作为原生轮次边界：`end_turn` 记为 completed，`cancelled`/`interrupted` 记为 aborted，`error` 记为 failed，`refusal` 记为 completed。没有该记录的旧会话只做弱推断：该轮最后一条助手块 `status=completed`、带 `message.usage` 且之后没有工具块时，才记为 `inferred_final_reply`（handoff 的 `hint=inferred`）；其余旧轮次仍按末段信号或静默候选处理，不推断为已完成。

一个 351 次调用的样本共 15 轮，其中用户输入 7 条、后台任务通知 6 条、压缩摘要和系统注入各 1 条。

**子代理归属**　`agent-*` 会话独立统计 token 与积分。`scan_all()` 记录 `is_sub`、`agent`、`root`、`first_ts` 和 `agent_reqs`。父子关联优先匹配子会话的 `rootRequestId` 与派发方的 `conversationRequestId`，缺少关联键时按 5 秒时间窗推断。子会话也可作为父级。首页在同页显示缩进关系，跨页或无法匹配时标注父级状态。

历史样本中，两次 `Agent` 调用分别对应一个 `Explore` 子会话，时间差为 16–33 ms，两个子会话共享 `rootRequestId`。DSH、ZCode、Codex 与 OpenCode（`parent_id`）使用可核实的父 ID，Antigravity 暂无可靠归属记录。

**调用与可见范围**　`rawUsage` 提供 `prompt_tokens`、`prompt_cache_hit_tokens`、`completion_tokens` 与 `credit`。并行工具调用中可能只有首条 `function_call` 包含独立用量。仍在写入的末尾半行会暂时跳过。

压缩标记 `isCompacted`、`compactType`、`isSummary` 用于识别可见区间起点 `vf`。可见字数统计 `[vf, ctxN)` 内的文本。请求还可能包含源记录未提供的系统提示与工具定义，字符数不能直接换算成输入 token。可见范围修正不改变 `rawUsage`。未命中输入量为 `miss = pin − hit`。[压缩事件校验](../guide/features.md#压缩事件校验)

## 首页与统计页

**调用数**　首页使用索引扫描统计，详情与 `/stats` 使用完整调用序列。并列调用与最终回答的计数可能不同。历史样本中同一会话的首页为 1026 次，详情为 1328 次。[实测数据](benchmarks.md)采用后者。错误或取消的零输入记录保留在调用列表中，不增加命中率的输入分母。

**费用估算**　首页指标、工作区小计和会话列表共用轻索引。`session_cost()` 按模型输入量占比分摊命中量和输出量，首页不会把最终回答另计为独立计费调用。`/stats`、`/api/stats` 和 `/api/sessions` 的 `cost` 则按完整解析的摘要逐调用汇总 `pricing.cost_cny`。

### 首页范围与对账

本机首页默认计入隐私会话的统计量，公开 API 排除隐私会话。存在隐私规则时，日期栏提供「含隐私统计」和「仅公开」两个选项。`/?public=1` 在筛选、聚合、绘图和分页前使用与公开 API 相同的会话集合。切换范围不更改任何隐私规则。仅公开页仍含公开会话的本地信息，不能当作脱敏分享材料。

核对数据时，先固定可见范围、平台、工作区和时区，再选择对应的数字。

| 页面 | 同口径的核对方法 |
| --- | --- |
| 首页默认的调用日 | 比较完整月历同一格的精确提示和单日起止的累计输入 |
| 首页仅公开、按调用日 | 从 `/api/sessions?fields=days&limit=0` 按目标日期汇总 `days`。不要再对会话列表传 `from/to`，它们按修改日过滤 |
| 首页仅公开、按修改日 | 对照 `/api/sessions?from=…&to=…&limit=0` 返回的会话数、调用数和输入输出 |
| 全局统计的公开总计 | 使用页面下方的 JSON 链接核对完整解析的统计。Codex 会话索引合并多个文件的用量，详情使用主文件。WorkBuddy 首页和详情对并列调用及最终回答的计量也可能不同 |

### 首页时间范围

首页默认显示全部。起止日期都按服务器本地自然日计算，包含首尾两天。可以先选任一端，起止日期相同表示完整一天。日界从本地零时算到次日零时之前，适用于夏令时切换日。

| 首页选项 | 会话与用量范围 |
| --- | --- |
| 调用日（默认） | 有计费调用的会话在范围内只计一次。调用数、输入、命中、输出和积分取范围内的逐日汇总。跨日会话可以出现在多个单日视图中。没有任何调用日期的旧记录回退到会话修改日并提示。 |
| 修改日（`time_by=mtime`） | 以会话最后修改日期选择整段会话，整段用量归到修改日。与 `/api/sessions` 和 `/api/stats` 的选会话条件相同。 |

例如一条会话周一输入 100、周二输入 300 并结束。按调用日看，周一为 100，周二为 300，两天合计 400。按修改日看，周二计入全部 400。会话数按所选范围去重，不能把每日会话数直接相加。

首页的指标、环图、月历、工作区与列表使用同一组筛选。月历固定显示三个自然月，圈定范围外的格子显示斜纹。悬浮提示给出精确输入量。会话轮数、最后修改时间、源文件体积与详情仍描述完整会话。首页成本沿用模型输入占比分摊命中和输出的估算方式，筛选时仅用范围内用量。

全局统计页、`/api/stats` 和 `/api/sessions` 仍按修改日选择整段会话。全局统计页的活动日历展示所选会话中调用实际发生的日期。核查逐次调用可使用 `/api/analytics/aggregate`。完整会话摘要、详情调用表和隐私可见范围存在差异，详见 [API 口径](../api-detail/analytics.md#统计口径)。内部逐日扩展数据不通过会话 API 返回。

## 积分与费用估算

### WorkBuddy 积分单价

2026-11-06 的本机样本包含 3953 次 DeepSeek 调用。以未命中输入、缓存命中输入和输出量拟合 `rawUsage.credit`，最小二乘残差的均方根约为 0.003 积分。观测到三个档位，下表单位为积分 / 百万 token。

| 档位 | 未命中输入 | 缓存命中输入 | 输出 | 典型时段（北京时间） |
| --- | ---: | ---: | ---: | --- |
| 谷 1× | 14.29 | 0.286 | 57.14 | 12–14、18–次日 09。周末与部分活动日全天 |
| 峰 2× | 28.57 | 0.571 | 114.29 | 09–12、14–18 |
| 新档 4× | 57.14 | 1.143 | 228.57 | 2026-11-05 15:25 起出现，11-06 的 deepseek 调用全部落在此档 |

三个档位中，未命中输入、缓存命中输入与输出的单价比约为 50∶1∶200。倍率同时作用于三项，跨日比较需先核对档位。

11 月 6 日 15–17 时的 174 次 DeepSeek 调用记录为 4× 档，实付 69.88 积分。按历史同一时段的 2× 档估算为 34.62 积分，相差约 102%。这批记录同时出现 `rawUsage.quota` 字段，先前 1× 和 2× 样本中未观察到该字段。

`/stats` 的「积分/万未命中」按 `总积分 × 10,000 ÷ 有积分会话的未命中输入 token` 计算。分母为 0 时返回 0。样本值约为 0.58。该指标包含输出计费和不同倍率，适合观察趋势，不能直接作为单价。

### 跨平台成本估算

各平台的 `cost` 按 `pricing.py` 收录的刊例价折算为人民币，用于排序与横向比较。订阅、折扣、长上下文附加费和未收录的峰谷规则可能使实际账单偏离估算；DeepSeek 峰谷与 Gemini 3.8 Flash 引导价已按调用时间戳折算。`credit` 仅来自 WorkBuddy 原始记录。其他平台显示估算金额，无法估算时显示破折号。

`/api/stats` 分别提供未命中输入 `cost_fresh`、缓存读取 `cost_cache` 和输出 `cost_out`。即使命中率达到 96%，较大的缓存读取量仍可能形成主要开销。页面的「未命中 token 归因」按 `tools` 汇总各工具的未命中量和估算金额。历史样本中 Bash 约占一半。

`pricing.price_src()` 返回 `list` 表示采用公开刊例价，`approx` 表示沿用相近档位，`fallback` 表示未收录模型使用默认估算档。

### 价目表快照

以下为仓库 2026-12-31 的定价快照。混元 Hy4.1 flash / Hy4 / Hy3 / Flash、智谱 GLM-5.4 / 5.3 / Flash / FlashX、
DeepSeek V4.1 Flash / V4 Pro、Kimi K3.2 Flash / K3.1 Pro / K3、阶跃星辰 Step 5、MiniMax M4 / M3 / Flash、
通义千问 Qwen4 / 3.8 Max、蚂蚁百灵 Ling-3.2 / 3.3-flash、Google Gemini 3.8 Flash / 4 / Helium / 3.5 Flash-Lite、
OpenAI GPT-5.6 / 6.2 / 6.3 系列、Anthropic Claude 5.6 / 5.5 / Fable 5.2 都取自厂商官方定价页
（来源见 `pricing.RATES` 第四列）。美元按 `6.70` 折算（2026-12-31 央行中间价 6.6988）。
DeepSeek、Kimi、GLM、混元、阶跃、MiniMax、百灵和通义直接采用人民币价格。

DeepSeek 峰谷按调用时间戳计算：北京时间周一至周五（不含中国法定节假日）9:00–12:00、14:00–18:00
为高峰，三档价格翻倍，其余时段含周末和法定节假日全天为空闲；2026 / 2027 年法定节假日按国务院办公厅
安排内置，缺时间戳按空闲计。Gemini 3.8 Flash 的引导价 `$0.75 / $0.075 / $3.75` 到 2026-12-31 为止，
2027-01-01（北京时间零点）起按标准价 `$1.50 / $0.15 / $7.50` 计，两段都按调用时间自动选择。
Hy4 在 TokenHub 至 2026-12-31 五折，快照始终按刊例全价（`hy4-flash` 活动已于 11-30 到期）。
GPT-5.6 Sol 促销已到期并恢复基准价 `$5 / $0.50 / $30`。Ling-3.2-flash 免费期已结束。
GPT-5.6 Terra、GPT-6.2 与 GPT-6.3 Astra 按 ≤272K 短上下文档计，Claude Haiku 5.5 按 ≤100K 计，
MiniMax M3 按 ≤512K 计，长上下文倍率不加价。`codex-auto-review` 是 Codex 自动审查的任务别名，
官方按套餐计、未公布按量刊例价，快照沿用中端档并标为 `approx`。本地 Qwen 模型缺少 API 价格，使用 `fallback`。

## 样本结论

以下为本机历史样本，`/stats` 按当前可见数据重新计算。

- **缓存命中**　2026-11-06 的样本累计输入约 9.89 亿 token，命中率 98.32%。计费需分别考虑缓存读取、未命中输入与输出单价。
- **上下文组成**　工具结果与系统注入占主要部分，用户输入占比较小。
- **命中率骤降**　排除压缩事件后，共有 53 次从上一次高于 80% 降至本次低于 50%。间隔 1–10 分钟的记录最常见，触发原因无法从本地记录确认。
- **重启前后用量**　一次重启后的首次调用包含约 33.7 万上下文 token，消耗 9.47 积分，第二次调用消耗 0.43 积分。单次对照受缓存与倍率影响，不能单独用于估计重启成本。
