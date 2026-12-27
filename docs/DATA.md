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

源文件只读。磁盘索引默认关闭，开启 `--cache-db` 时使用独立的 SQLite 文件。自动更新检查参见[服务参数](CONFIG.md#服务参数)。[API 字段字典](API-ANALYTICS.md#字段元数据)

## 各平台的统计口径

- **Codex** 的 `token_usage_record.usage` **就是本次调用增量**，累计值在 `turn_token_usage` /
  `thread_token_usage`；对 usage 再差分会重复计数。老版本只有 `event_msg/token_count`
  时才回退差分，且两者不混用。
- **Codex 的会话和线程**。恢复时可能在新 rollout 中重放历史。用量索引按 `session_id` 分组，按 `(ts, pin, pout, model)` 去重，避免重复计入同一次调用。根据 [SessionMeta](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/protocol.rs#L3418-L3420)，同一根会话下可以有多个不同 `id` 的线程。守候会先识别具体线程，再合并目标线程的原生轮次。旧记录缺少 `session_id` 时沿用 `id`。
- **压缩文件**：Codex 的 `.jsonl.zst` 与 DSH 的 `.jsonl.zstd` 都走 `sources/_zstd.py` ——
  ctypes 直连系统 libzstd（Linux `libzstd.so.1` / macOS `.dylib` / Windows `libzstd.dll`、
  `zstd.dll`，含 PATH 与常见安装位置），找不到再退 `zstd` 命令行，最后才可选尝试
  Python 3.14 标准库 `compression.zstd` 或环境已安装的 `zstandard`（`read_across_frames=True`）/ `pyzstd`，仍不引入必选第三方包。
  `rglob("*.jsonl")` 匹配不到压缩文件，必须单独枚举。
- **DSH 是多帧 zstd**（每次 flush 追加一帧），只解第一帧会静默丢内容；`_zstd.py` 用
  `ZSTD_decompressStream` 循环解码。用量在 `assistant/message.data.usage`
  （`inputTokens` 未缓存 / `cacheReadTokens` 命中 / `cacheWriteTokens` / `outputTokens`），
  本工具按 `pin = 三者之和`、`hit = cacheRead` 映射，与 WorkBuddy 侧同口径；模型取
  `message.source.model`，`delegationDepth > 0` 标为子代理。事件流只到消息粒度，
  **不宣称** DSH projection 里的 surface 级 token 归属。
- **ZCode** 的 `message.sequence` / `part.sequence` 实测全为 0，无法按序列切上下文，
  `ctxN` 只能按 `part.time_created` 推进（用 `<=`，才能把同一毫秒完成的工具结果算进去）；
  `part` 变更签名同时纳入 `(count(*), max(rowid), max(time_updated))` 以捕获原地更新（老库无 `time_updated` 列时自动回退两列）；
  逐调用必须认 `model_usage`，`turn_usage` 只做交叉校验（实测两者 `sum(input)` 差 0.006%）。
- **零输入调用**（`status=error/cancelled`）保留在调用列表里，但不计入命中率与积分 / 成本
  分母，与 WorkBuddy 侧口径一致。
- **成本 `cost` 为全平台口径**：WorkBuddy 与 Codex / ZCode / DSH / Antigravity 一样，都按
  `pricing.py` 刊例价逐调用估算（`pricing.cost_cny` 汇总，`≈¥` 展示，不是账单）；
  **积分 `credit` 只有 WorkBuddy 有**。外部平台的页面里不出现任何积分字样：分组标题给
  `≈¥x.xx` 小计，工具 / 调用 / 冷启动等列表行里原本写死 `0.00 分` 那一格改成
  `≈¥x.xx`（拿不到估算值时留破折号），排序也改按估算成本。WorkBuddy 侧以真实积分为
  主口径、成本估算照常提供，混合视图按行各显示各的。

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
依次判定五类；`t["q"]` 保留前 120 字展示文本，`scope=turns` 用 `idx` 回查提问原文，新增的 `t["disp"]`
只负责列表展示（非真人输入给一句可读摘要，不铺整段 XML）。本机一个 351 次调用的
会话实测 15 轮 = 7 条真人输入 + 6 条后台任务通知 + 1 条压缩摘要 + 1 条纯系统注入。

**子代理是独立会话**：`Explore` 等子代理运行在 `agent-*` 前缀的独立 jsonl 里，行内有
`providerData.isSubAgent` 与 `agent` 标记，token / 积分单独计费，不会并进主会话的统计。
`scan_all()` 给每个会话记 `is_sub` / `agent` / `root` / `first_ts` / `agent_reqs`，
主会话另记 `Agent` 工具调用的时间戳。**记录里没有父会话 id**，但子会话的
`rootRequestId` 等于派发它的那次 `Agent` 调用的 `conversationRequestId`，所以首页的
「主会话 → 子代理」优先用这个键精确匹配；子会话没有关联键时才退回
时间戳就近匹配（5 秒窗口）。子会话也可作为父级。DSH、ZCode 和 Codex 使用日志中可验证的父 ID。Antigravity 暂无可靠关系。
匹配上的父子在首页会话列表里收编成缩进子树，父行标数量、子行标「派生自」；
跨页或匹配不上的子代理不收编，改在行内注明父级 / 未能定位，避免重复或丢失。
本机实测：1 个主会话的 2 次 `Agent` 调用对应 2 个 `Explore` 子会话（相差 16–33 ms），
两者共享同一个 `rootRequestId`。

`rawUsage` 用到 `prompt_tokens`、`prompt_cache_hit_tokens`、`completion_tokens`、`credit`。
`providerData.isCompacted` / `compactType` / `isSummary` 用于识别上下文压缩，
决定每次调用的可见区间起点 `vf`。更多细节参阅 [FEATURES.md](FEATURES.md) 的「压缩感知」。
并行工具调用里只有第一个 `function_call` 带 usage，其余标「并列调用 · 无独立 usage」。
末尾半行（客户端正在写入时）会跳过而不是让整个会话报错。

**可见字数 ≠ 输入 token**：可见字数是 `[vf, ctxN)` 区间内中文/代码等字符数，
真实 `prompt_tokens` 还包含系统提示与工具 schema（不在 jsonl 里）。
`miss == pin − hit` 在全库逐条成立，命中总量本身准确；
统计修正动的只是「哪些块算进这次调用」，从不动 `rawUsage` 的任何数字。

**两个「调用数」口径**：索引页 `/` 显示 `scan_all()` 数到的 `function_call` 条数
（最大会话 1026），会话页与 `/stats` 用完整解析后的调用序列（同一会话 1328）——
多出的是不带独立 usage 的并列调用与最终回答。实测章节统一用后者；更多细节参阅 [BENCHMARKS.md](BENCHMARKS.md)。

**首页金额口径（快速扫）**：索引页 `/` 的一排 KPI（模型调用 / 累计输入 / 输出 token / 积分 / 估算成本）、会话列表行与工作区分组标题的金额，一律来自 `_scan_acc` 的轻扫描字段——成本用 `session_cost()` 按各模型输入 token 占比分摊 `hit`/`pout` 后套刊例价估算，与同排其它数字同源一本账。`/stats`、`/api/stats`、`/api/sessions[].cost` 则用完整解析的 `digest` 逐调用 `pricing.cost_cny` 精确汇总。两套口径各自标清：首页轻扫描不把最终回答当作独立计费调用，因此即使某个数据源把 usage 记到回答行，首页内部也不会出现「积分与估算成本打架」。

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

首页默认显示全部。起止日期都按服务器本地自然日计算，包含首尾两天。可以先选任一端，同一天选两次代表完整一天。日界从本地零时算到次日零时之前，适用于夏令时切换日。

| 首页选项 | 会话与用量如何计入 |
| --- | --- |
| 调用日（默认） | 只要所选日期内有计费调用，会话就出现一次。调用数、输入、命中、输出和积分取范围内的逐日汇总。跨日会话可以出现在多个单日视图中。没有任何调用日期的旧记录回退到会话修改日并提示。 |
| 修改日（`time_by=mtime`） | 以会话最后修改日期选择整段会话，整段用量归到修改日。与 `/api/sessions` 和 `/api/stats` 的选会话条件相同。 |

例如一条会话周一输入 100、周二输入 300 并结束。按调用日看，周一为 100，周二为 300，两天合计 400。按修改日看，周二计入全部 400。会话数按所选范围去重，不能把每日会话数直接相加。

首页的指标、环图、月历、工作区与列表使用同一组筛选。月历固定显示三个自然月，圈定范围外的格子显示斜纹。悬浮提示给出精确输入量。会话轮数、最后修改时间、源文件体积与详情仍描述完整会话。首页成本沿用模型输入占比分摊命中和输出的估算方式，筛选时仅用范围内用量。

全局统计页、`/api/stats` 和 `/api/sessions` 仍按修改日选择整段会话。全局统计页的活动日历展示所选会话中调用实际发生的日期。核查逐次调用可使用 `/api/analytics/aggregate`。完整会话摘要、详情调用表和隐私可见范围存在差异，详见 [API 口径](API.md)。内部逐日扩展数据不通过会话 API 返回。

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
（实测 Bash 长期占一半），点开才是逐工具表格；数据来自 `/api/stats` 的 `tools`。WorkBuddy 的真实积分仍看「累计积分」；
未收录的模型走中端估算档，
`pricing.price_src()` 会明确返回 `fallback`，沿用上一代档位的近似值返回 `approx`，
官方刊例价才返回 `list`。最贵调用列表已改为按这个估算值排序，
否则没有积分字段的平台会排到末尾。

价目表 **2026-12-21 逐条复核过**：混元 Hy3 / Hy4 / Flash、智谱 GLM-5.4 / 5.3 / Flash、
DeepSeek V4.1 Flash / V4 Pro、Kimi K3 / K3.1 Pro、阶跃星辰 Step 5、MiniMax M4 / M3 / Flash、
通义千问 Qwen4 / 3.8 Max、蚂蚁百灵 Ling-3.2-flash、Google Gemini 3.8 Flash / 4 / Helium、
OpenAI GPT-5.6 / 6.2 / 6.3 系列、Anthropic Claude 5.5 / Fable 5.2 都取自厂商官方定价页
（来源写在 `pricing.RATES` 第四列）；美元按 `6.71` 折算（2026-12-21 央行中间价 6.7083）。
国内厂商（DeepSeek / Kimi / GLM / 混元 / 阶跃 / MiniMax / 通义）直接采用官方人民币价，
不再走「美元 × 汇率」多绕一层。

几个已知时点差异不进计算：Hy4 在 TokenHub 至 2026-12-31 五折（`hy4-flash` 活动已于
11-30 到期）；GPT-5.6 Sol 促销已到期并恢复基准价 `$5 / $0.50 / $30`；Gemini 3.8 Flash
的引导价到 2026-12-31 为止，之后输入 / 输出翻倍到 `$1.50 / $7.50`、缓存 `$0.075 → $0.15`；
Ling-3.2-flash 上线前两周免费期已结束。GPT-5.6 Terra、GPT-6.2 与 GPT-6.3 Astra
按 ≤272K 短上下文档计，Claude Haiku 5.5 按 ≤100K 计，MiniMax M3 按 ≤512K 计，
长上下文倍率不加价。DeepSeek 工作日下午高峰时段三档价格翻倍，本表固定取空闲时段价，
因此那段时间的调用会低估。`codex-auto-review` 是 Codex 自动审查的任务别名，官方按套餐计、
不公布按量刊例价，表里沿用中端档并标为 `approx`，不冒充官方价；本地 Qwen 模型没有 API 价，
仍走 `fallback`。

ZCode 的 sqlite 没有 system 角色，`sources/zcode.py` 的 `system_prompts()` 可以从
`~/.zcode/cli/rollout/model-io-*.jsonl` 补出系统提示与工具 schema（本机去重后 4 种、
平均约 8.5K 字、每次 55 个工具）；该快照覆盖不全（170/1287 次调用），只作补充，
不参与逐调用统计，避免与 `model_usage` 重复计数。

## 样本结论

本机样本上的结果；页面 `/stats` 实时重算。

1. **输入的大头是缓存，不是新内容。** 全库约 9.89 亿输入 token，98.32% 命中缓存
   （2026-11-06 实测，页面实时重算），真正计费的是剩余部分加输出。
2. **上下文构成里，用户输入只占很小一块。** 工具结果与系统注入占绝对多数。
3. **缓存失效是常态。** 全库找出 53 次「前一次 >80% 命中、这次 <50%」的断点
   （压缩点已排除，不算缓存失效），短间隔（1–10 分钟）最常见，
   触发机制无法从本地数据确定。
4. **重启很贵，且单价随时段/档位变。** 重启后第一次调用要重算整段历史，
   成本 ≈ 未命中上下文 token × 当档单价（峰档 28.57 积分 / 百万 token，谷档减半，
   4× 档翻倍，更多细节参阅上文单价表）。实测 33.7 万上下文 → 9.47 分，
   第二次调用就恢复到 0.43 分。
