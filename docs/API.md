# token-trace 程序接入指南（JSON API）

面向数据分析脚本、Notebook 与 BI 取数。网页版 `/api` 页是给人看的接口清单，本文补充
**字段字典、量纲、取数范式与扩展性说明**。

> **适用范围**：`v2.1.1` 及以上（分析端点自该版本起进入 Release）。`v2.2.1` 提供 20 个
> HTML 页面 / 27 个 JSON 端点；`v2.1.1` 之前没有 `/api/analytics/calls`，端点也更少。
> 任何版本都以服务自身的 `/api` 页为实时清单。

**v2.3.0** 构建有 30 个 JSON 端点，含两个只读交接入口和[用量前后对照](#用量前后对照)。[交接协议](#按证据交接)与新增查询需要配套的服务版本。

**v2.3.1** 构建有 31 个 JSON 端点，新增[轮次状态](#轮次状态)。需要持续等待时优先运行 `tt wait SID --reply --json`，命令会处理游标、截止时间和退避。

---

## 1 HTML 与 JSON 的关系

项目采用**零 JavaScript 的服务端渲染**。21 个 HTML 页面由服务端直接算好、拼成完整网页
吐给浏览器，页面里所有 `/api` 链接都是给人点开核对的 `<a href>`，没有 `fetch` / AJAX。

`GET /demo` 和 `GET /demo?lang=en` 展示虚构的交接练习。只按语言选择展示内容，不使用 SID 或工作区，不增加 JSON 端点。网页和 CLI 导出都使用固定样本。

两者是同一份内存数据的两种导出（`df.to_html()` vs `df.to_json()`）
- **JSON 不写盘**：每次请求现算 `json.dumps()` → 通过 socket 发出 → 用完回收。服务端
  查询全程只读源数据，响应不落盘，也不在内存里留一份「JSON 副本」
- 新增 API 不影响页面；改页面也不改 API 契约

---

## 2 快速开始

### 先确认服务可达（Agent / 脚本接入必读）

下文示例默认服务已在 `127.0.0.1:8765` 运行。Agent 或自动化脚本不要假设端口一定通，按以下顺序：

1. **端口与令牌**：端口取 `TRACE_PORT`（缺省 `8765`），base 为 `http://127.0.0.1:$PORT`；
   `TRACE_TOKEN` 非空时每个请求加 `Authorization: Bearer $TRACE_TOKEN`。
2. **探活**：`GET $BASE/api/health` 返回 **200** 且响应头 **`Server: TokenTrace/`** 才算本服务
   （只看 200 会把占用端口的其它程序误认成 token-trace）。本机请求绕代理：curl 加 `--noproxy '*'`。
3. **没起再拉起**（无头、幂等，不弹浏览器）：

   | 环境 | 启动 | 探活 / 状态 |
   | --- | --- | --- |
   | Linux 源码 checkout | `TRACE_NO_BROWSER=1 ./start.sh` | `./start.sh status` |
   | Linux deb 安装 | `TRACE_NO_BROWSER=1 token-trace` | `token-trace status` |
   | Windows 源码 | `.\windows\start.ps1 start -NoBrowser` | `.\windows\start.ps1 status` |
   | Windows 单文件 | `.\TokenTrace.bat start` | `.\TokenTrace.bat status` |

   四种环境的 status 退出码 0 表示确认运行中，1 表示未运行或异常。
4. **仍不通就停下报告用户**：可能端口被其它程序占用或 `TRACE_TOKEN` 不一致；**不要擅自换端口另起实例**
   （会重复扫描，并与既有实例共用隐私配置）。
5. 服务无访问默认 10 小时后自动停止（`--idle-timeout`），长任务每次用前重新探活。
   `start.sh` / `token-trace` 发现源码更新时会重启旧实例；只读查询时不要无故改动源码。

```bash
PORT="${TRACE_PORT:-8765}"
# 设了 TRACE_TOKEN 时再加：-H "Authorization: Bearer $TRACE_TOKEN"
curl --noproxy '*' -sS -D - -o /dev/null "http://127.0.0.1:$PORT/api/health"
# 期望：HTTP/1.1 200 OK 且响应头含 Server: TokenTrace/<版本>
```

### 启动与首个请求

```bash
# 启动（默认 127.0.0.1:8765）
cd token-trace && ./start.sh
# 或
python3 -B trace_server.py --port 8765 --warm

# 探活
curl --noproxy '*' -sS http://127.0.0.1:8765/api/health

# 取一页调用宽表
curl --noproxy '*' -sS "http://127.0.0.1:8765/api/analytics/calls?limit=3" | python3 -m json.tool
```

**鉴权**：默认只监听 loopback、无鉴权。绑定非本机地址（`--host`）时**必须**配 `--token`，
请求带 `Authorization: Bearer <token>`。**无 CORS**，浏览器里的 BI 工具不能直连，
请用后端脚本 / Notebook 取数，或自行加一层反向代理。

> 本机若设了 `HTTP_PROXY` / `HTTPS_PROXY`，`127.0.0.1` 的请求需绕过代理
> （curl 加 `--noproxy '*'`；Python 用 `ProxyHandler({})`），否则可能拿到 502。

首页启用隐私模式后，该会话从 API 列表、搜索、工具统计和聚合中排除，按 ID 请求返回
HTTP 404。工作区默认规则覆盖该组的现有及后续会话。关闭会话或工作区隐私时，本机管理表单逐次校验隐私密码。 [隐私模式使用说明](USAGE.md#隐私模式)

---

## Agent 查询

`v2.2.1` 已提供 `sessions`、`brief`、`timeline` 和 `actions` 等查询。下文的[按证据交接](#按证据交接)和 [Codex 异步执行](#codex-异步执行)在 v2.3.0 中提供。用 `GET /api/schema` 检查运行中服务的 `data.endpoints[].route`，比较路径时去掉问号和后面的参数。源码目录中的技能文件可能比已启动的服务更新。

以下路径都用 GET，只返回公开会话。会话 ID 带平台前缀时保留前缀。`idx` 是从 0 起的上下文块号，`seq` 是从 1 起的会话内调用号，`ts` 按 Unix 毫秒给出，未知时为 0 或空。

### 检索与刷新

- `/api/sessions`、`/api/search`、`/api/find`、`/api/actions`、`/api/waste` 和 `/api/tools?view=carry` 支持 `ws`、`ws_mode`、`exclude_sid`。`exact` 为默认值，`tree` 包含下级目录，`contains` 忽略大小写匹配子串，`here` 把 `ws` 当作当前目录，选最近的上级工作区。排除多个 ID 用逗号分隔。
- Windows 盘符路径和 UNC 路径在筛选与分组时忽略大小写、统一斜杠。`contains`、调用宽表和聚合接口都能用 `项目\Demo` 或 `项目/Demo` 查找 Windows 工作区。POSIX 路径精确匹配时区分大小写。
- 首页和 API 用同一个名称展示同一 Windows 目录。例如 Antigravity 的 `file:///d:/Demo%20Repo` 与其他来源的 `D:\Demo Repo` 合并为一个工作区。隐私规则仍按来源的原始路径分别生效。
- `/api/search?q=singleflight&kind=user,assistant&sort=latest&group=session&per=2` 按会话分组，`limit` 限制组数，`per` 限制组内命中数。会话按 `mtime` 倒序，`latest` 优先取各会话中的后期记录。触及单会话配额时计入 `meta.capped_sessions`。需要逐块查全可用 `/api/find`。`/api/sessions?sort=latest` 可全局按最近修改时间排序。
- 指定 `sid` 且不分组时，`/api/search` 与 v2.3.0 的 `tt search --sid SID` 默认 `per=0`，仍受 `limit` 限制。CLI 默认 `limit=10`，跨会话或分组检索默认 `per=2`。显式传入 `--per` 时以该值为准，分组时须为正数。
- 两个检索接口支持 `sort=latest`、`kind=user,assistant,tool_call,tool_result,injected` 的任意子集、`snippet_chars` 和 `time_by=event`。日期用 `from` / `to`，默认按会话最近修改日筛，`event` 按消息本地日期筛，缺时间的消息不参与日期区间。`kind` 只筛块。`scope=turns` 查原提问，`idx` 是轮号，`block_idx` 才是块号。`scope=all` 中同一块兼作输出时去重。
- `fresh=1` 用于上述列表、单会话端点和工具查询，跳过索引 TTL 核对来源变动。单文件未变时可复用详情，多分片或共享库按增量签名检查。`/api/find?refresh=1` 还跳过结果缓存。宽表、排行和分组统计的 `refresh=1` 保留强制重扫行为。
- `/api/find` 拒绝非法日期。`/api/search?strict=1` 和 `/calls/<seq>/context?strict=1` 分别严格校验日期和 `state`，保留旧调用方默认行为。越界轮号和显式指定的越界输出段返回 404。没有输出段且未传 `seg` 时仍返回空列表。

### 接续与增量读取

| 请求 | 结果 |
| --- | --- |
| `/api/s/<sid>/brief?last=5&budget_chars=4000` | `dialogue` 取最近用户消息与助手回复，`actions` 摘录修改、测试和近期操作，`background` 提供早期请求和最近的压缩摘要。三组初始配额为 50%、35%、15%，未用预算会重新分配。预算按各项 `text` 的字符数计，元数据单列。 |
| `/api/s/<sid>/timeline?around=59&before=5&after=8` | 按原始块号顺序读附近的消息。可按 `kind` 过滤。默认正文预算 6000 字。 |
| `/api/s/<sid>/timeline?after_idx=59&limit=20&fresh=1` | 取 #59 之后的新增块。继续用 `meta.next_after_idx`，看 `meta.has_more`。`around` 和 `after_idx` 互斥，两者都省略时取末尾。 |
| `/api/s/<sid>/blocks/<idx>?around_pos=12000&limit=600` | 围绕字符位置取一段原文，不能同时用 `offset` 或 `full=1`。 |
| `/api/s/<sid>/calls?after_seq=33&fresh=1` | 只返回序号大于 33 的调用。`/turns/<n>` 还给出可确定的 `first_idx/last_idx`、`first_seq/last_seq`、`first_ts/last_ts`。 |

摘录按规则选取，`url` 指向来源块，`result_idx` 指向工具结果。`truncated` 表示只展示部分内容。`result_has_failure` 表示结果文本里有失败信息，与命令退出状态分开判断。工具执行和助手说法分开核对，最终状态由调用方根据后续记录判断。部分来源只保留了助手块，无法准确关联的回答可以通过时间线查看。

### 按证据交接

从工作区开始用 `GET /api/handoff?ws=<当前目录>&ws_mode=here&fresh=1`。服务在可见会话中确定最近的上级工作区，再应用 `exclude_sid`（多个用逗号）和 `src`。不传 `ws`、模式不是 `here` 或混入 `sid` 时返回 400。

- `data.mode=empty` 表示没有匹配，不扩大范围。唯一匹配且 `offset=0` 时返回下方的 `handoff`。
- 多个匹配只返回 `data.mode=candidates`。每条候选给出 `sid`、`src`、修改时间 `mtime`（Unix 秒）、最后一次工具请求 `last` 和选择依据 `reason`。无工具请求时 `last=null`。不包含标题、对话、命令或交接正文。
- `meta.matched_sessions` 是筛选后的公开总数。按修改时间降序，`limit` 默认 3，范围 1 至 10。仅为当前页提取线索。翻页使用 `meta.next_offset`，保留原筛选参数。把 `limit` 设为 1 也不会自动选中多个匹配中的第一条。

v2.3.0 提供 `GET /api/s/<sid>/handoff?budget_chars=900&fresh=1`。与 `brief` 同一公开会话范围，使用同一个快照的原始块。隐藏或不存在的 SID 返回 404。结果只描述可见历史，未访问当前仓库和远端 CI。

v2.3.1 CLI 的 `handoff --lang en` 只在本地显示阶段使用英文标签。HTTP 不需要传入 `lang`，JSON 字段、证据选取、`refs` 和 `budget_chars` 口径均不变。英文渲染后的总长度不受该正文预算限制。

返回的 `data.mode=handoff`。用 `data.sid` 与每条记录的 `refs` 组合定位原文，块号从 0 起。每条记录的 `text` 为固定规则生成的说明，`basis` 标明依据，工具记录保留 `link_basis`、`status_basis` 和可用的异步 `execution`。不会附加原始命令、对话全文或日志。普通相对路径可显示源码文件名，含 SID 的结果仅供本机使用。

| 字段 | 阅读方法 |
| --- | --- |
| `goal` | 最近用户请求的主题提示，识别不了时只给回查入口。没有合适的用户消息时为 `null`。 |
| `completed` | 已观察到的差异、写入回执或验证记录。区分进程退出、输出推断和脚本内的检查统计。 |
| `failed` | 曾失败的尝试。只有同一命令在失败结果之后启动并通过，才用 `retry_refs` 指向复测。并行运行的另一进程不算复测。 |
| `pending` | 缺失回执、矛盾输出、改后未见复测、待核对的 CI 日志或助手陈述。测试启动后仍有修改时，退出码 0 不能确认覆盖最后的改动。 |
| `next` | 关联到块号的核查建议，不执行任何操作。 |

CI 日志之后若有可识别的 `git log --oneline` 调用和提交列表，`pending` 可包含 `kind=ci_revision`。它只引用本地对照材料的请求与返回，不附带提交哈希、标题或命令正文。不能由此推断 CI 的实际版本或结果。

`budget_chars` 范围 100 至 100000，默认 900。只统计上述字段的 `text` 字符，整条取舍，元数据和块号不计入。各栏轮流取证据，默认共 9 条，预算每增加 100 字可再列 1 条，最多 100 条。重复的异步统计等只展示最近一条，编号冲突分别保留。`meta.omitted` 分栏报告未展示条数。`meta.parts`、`skipped_lines`、`tool_results`、`last_compaction` 和 `coverage` 描述可见范围。

若有最近压缩点，`meta.pre_compaction_user_idx` 和 `meta.post_compaction_user_idx` 分别给出压缩前最后一条、压缩后第一条可识别的用户请求块号。跳过已识别的注入、任务包装及压缩摘要。缺少对应请求或没有压缩点时返回 `null`。Codex 压缩标记本身不占块，压缩后的首条请求可能与标记同号。块号只表示位置，不能推断两条请求属于同一任务或仍在模型可见范围内。

### 轮次状态

`GET /api/s/<sid>/turn-status` 立即返回一个公开会话的状态快照。每次查询都会检查可见性，不长期占用 HTTP 连接。没有提供 SID 以外的选会话方式。一次工作可以含有多次模型调用和进度播报。目标轮次与页面按照用户块划分的轮次号不一定相同。

| 参数 | 用法 |
| --- | --- |
| 无 | 查询最近一轮，取得 `meta.anchor` 和 `meta.cursor` |
| `turn` | 传入之前的 `meta.anchor` 固定同一轮。不要传消息块号或 `data.turn_id` |
| `after` | 传入开始观察时的 `meta.cursor`。返回之后新出现的第一轮，尚未出现时为 `waiting`。此时保留原游标，选中后改用 `turn` |
| `reply=1` | 明确终态时请求 `data.final_reply`，最多 4000 字符 |
| `reply=1&candidate=1` | 允许读取未确认结束的候选答复 `data.candidate_reply`。该请求不能证明静默持续时长 |

`turn` 与 `after` 互斥，使用同一 SID 的不透明值。格式错误或参数重复返回 400。隐藏和不存在的会话都返回 404。历史被替换、目标轮次丢失或文件归属不明时不能拿新一轮的回复补位。

以下为虚构的已完成结果节选。只有终态事件、没有对应公开消息块时，仍可返回明确状态，答复与块号为 `null`。

```json
{
  "ok": true,
  "data": {
    "sid": "codex-example", "turn_id": "turn-7", "status": "completed",
    "basis": "task_complete", "reason": null,
    "ended_at": "2026-12-27T00:12:29.000+08:00",
    "observed_at": "2026-12-27T00:12:31.200+08:00",
    "refs": [7, 12], "reply_idx": 12, "truncated": false,
    "final_reply": "检查已结束，仍有一项未通过。"
  },
  "meta": {"time_basis": "completed_at", "reply_pending": false}
}
```

- `data.status` 为 `running`、`waiting`、`completed`、`failed`、`aborted` 或 `unknown`。其中 `running` 只表示有开始记录、尚未读到终态。服务没有探测 Agent 进程是否存活。CLI 另有 `timeout` 和 `idle`，见[等待规则与退出码](USAGE.md#等待一轮工作结束)。
- `data.basis` 给出原始事件类型或候选请求依据，`reason` 说明无法判断的原因。`refs` 为可复核的会话块号，`reply_idx` 为答复块号，0 是合法编号。终态事件本身不新增消息块。查看完整回复时检查 `truncated` 并用原始块接口回查。
- `ended_at` 优先使用来源的完成时间，缺失时使用终态记录时间，分别对应 `meta.time_basis=completed_at` 和 `event`。没有可信时间时为 `null`。`observed_at` 为状态查询时间，`last_activity_at` 为最近可定位的活动时间。时间是含时区的 ISO 8601，不用文件 mtime 推算结束时刻。
- `meta.activity` 只用于同一目标的变化检测。`idle_eligible` 表示可以开始观察静默，`retryable` 表示快照可能正在写入，`reply_pending` 表示 Codex 终态对应的公开正文尚未确认。CLI 会对缺正文做短暂复核。等待结果另带 `data.already_finished`、`meta.elapsed_seconds` 和 `meta.polls`。超时且已取得起点时给出 `meta.wait_cursor`。
- Codex 关联 [原生轮次事件](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/protocol.rs#L2348-L2378)与[正式消息阶段](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/models.rs#L994-L1004)。仅有进度、单次调用或可恢复错误不触发完成。同一 SID 的多个文件按原生轮次合并，压缩不单独拆轮。DeepSeek Harness 按[原生 turn/end 原因](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/core/session/src/types.ts#L202-L231)区分完成、错误、中断和未知。旧记录若只含消息则无法还原强终态。
- WorkBuddy、ZCode、Antigravity 的助手消息最多作为静默候选。已知待决工具、审批、子代理或不完整快照阻止静默判定。完成回复不代表代码检查通过。请按当前授权另查 `handoff` 和原始回执。

#### 跨分片核查与续等

- Codex 的 [SessionMeta](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/protocol.rs#L3418-L3420) 同时给出 `session_id` 和 `id` 时，前者标识根线程，后者标识具体线程。守候根会话时排除其他线程的事件和答复。只有一个字段的旧记录沿用原 SID。目标分片还须通过工作区、父会话和文件签名核验。按原生轮次 ID、开始时间和片内顺序去重重放。普通详情选片、时间线、消息编号与用量统计保持原有口径。
- 多文件状态下，`meta.parts` 统计同一 SID 的候选文件，`meta.thread_parts` 统计实际参与轮次核对的文件。两者可能相差很大。例如 1 份主线程记录和 26 份子线程记录会显示 27 和 1，不能据此推断发生了 26 次压缩。
- `meta.parts` 表示多文件快照的成员数。只给出主详情中可核验的 `refs` 和 `reply_idx`。若正式答复只出现在其他片，`reply_idx=null`，`reply_ref` 提供 `part`（本次快照中从 1 开始的片序号）、`idx`（从 0 开始的片内块号）和 `turn`（不透明的轮次定位值）。不要把片内块号传给 `/blocks`。需复查时，在原 SID 的 `turn-status` 传 `turn=定位值&reply=1`。分片可能变化，片序号不作为长期身份。正文仍受长度上限约束。
- `pending_start` 表示最近的已知轮次已结束，尾部仍有未配对的消息或事件。此时无参数查询返回 `unknown`、`retryable=true` 和已核实的 `meta.cursor`，不返回上轮答复。可用原游标作 `after` 等待下一原生起点，已锁定的 `turn` 仍只核对该轮。仅有先到的用户请求时，`meta.part_issue` 为 `unbound_user`，默认 CLI 会继续等起点。若同时有未配对终态（`unbound_end`）或事件不完整（`incomplete_event`），默认 CLI 返回未知，避免误选后来的任务。
- `unverified_parts` 表示来源仍无法核实。可选的 `meta.part_issue` 只给固定类别，包括 `membership`（文件清单）、`session`、`workspace`、`parent` 和 `target_missing`（缺目标线程）。不返回路径、其他线程 ID 或正文。归属冲突时 `--next` 也不会猜测起点。若旧服务只回报 `multiple_parts` 或没有分类，核对常驻进程是否已更新。
- `ambiguous_turn` 表示轮次顺序或证据冲突，`history_changed` 表示找不到原目标。`unstable_snapshot` 表示读取期间发生变化或有残行。仅在文件增长、没有残行且仍能核对等待边界时给出 `meta.growing=true`，客户端按退避间隔继续等至总时限。其他不稳定读数只做有限重试。任何不稳定快照都不用于确认终态。多分片不作静默推断。
- `tt wait` 的 `meta.wait_cursor` 采用 `after:` 或 `turn:` 前缀。前者记录尚未出现新轮次时的原始起点，后者表示已选定轮次。续等用 `--cursor` 原样传回，不能与 `--next` 同用。游标不授权访问，重新校验权限和历史，不继承上次连接的静默时长。HTTP 调用方仍使用本节原有的无前缀字段 `after` 和 `turn`。
- CLI 和 MCP 返回 `completed`、`failed` 或 `aborted` 且目标起点有效时，`meta.next_cursor` 取值为 `after:` 加本次目标的定位值。需要连续观察时用它接收之后的第一轮。即使此时还有更新的轮次，也不会跳到历史末尾。`unknown` 和 `idle` 不推进边界。超时仍使用 `meta.wait_cursor`。重复使用同一游标可能再次读到同一轮，接收方按 SID 和 `turn_id` 去重。
- [`tt relay`](RELAY.md) 是基于本节接口的本地 CLI，没有新增 HTTP 端点或 MCP 工具。`new --json` 只返回 `nonce`。`arm` 和 `verify` 的 JSON 直接使用顶层字段 `status` 及对应的 `wait_cursor`、`next_cursor` 或 `review_cursor`，不返回答复正文。`review_cursor` 可作为 `tt wait --cursor` 的参数复核首轮，不代表验收通过。

### WorkBuddy 执行证据

前台 Bash 优先使用结构化退出码，缺失时仅识别完整的 Stdout、Stderr、Exit Code、Signal 封装。后台启动请求通过同会话的唯一任务编号关联 `TaskOutput`，`execution.steps[].via=task_id`。命令必须一致，运行中、增量残片或冲突编号不能证明检查通过。

`execution.state=reported` 表示收到了完整的终态输出，`final_idx` 指向该块。检查命令紧随的 `echo EXIT=$?` 与检查汇总能互相印证时，`reported_status` 和 `reported_exit` 记录文本判断。顶层 `status_basis` 为 `heuristic` 或 `none`，历史脚本打印的数字不会被当作原生进程退出码。缺少证据时仍按块号核实。

支持从起点完整返回的 `delta` 和 `full snapshot`，从中途开始的残片仍需核查。交接会识别 `user_query` 内的用户请求、与写入目标一致的成功回执，以及命令与返回相符的 Git 提交、快进、推送和跟踪状态。匹配的 WorkBuddy Markdown、RST 与记忆文件回执单列，避免将记录报告误判成代码改后未复测。

性能审计场景中，若历史 Git 内容和后续测量都有指标线索，`next.kind=baseline` 会指向两组证据，仍需确认基线版本与实验条件。Git 快进起点可能与实测版本不同。所有回执只说明历史操作。重新提交、清理、推送等仍需依据当前请求和授权判断。

### Codex 异步执行

`/api/actions` 和 `/api/s/<sid>/brief` 在识别到异步启动时，为启动操作附加可选的 `execution`。顶层 `result_idx` 始终指向启动请求的直接返回。轮询仍是独立操作，不改变原始块号和调用计数。

| 字段 | 含义 |
| --- | --- |
| `execution.steps` | 从启动到轮询的有序引用。每步保留 `idx`、`result_idx` 和原始 `link_basis`。后续步骤的 `via` 为脚本单元编号 `cell_id`、进程编号 `session_id` 或脚本给出的进程编号提示 `session_hint`。 |
| `execution.state` | `pending` 表示最后一次见到运行中，`unknown` 表示无法判定结果，`ambiguous` 表示编号冲突或轮询重叠，`exited` 表示有进程退出凭据。 |
| `execution.final_idx`、`execution.exit_code` | 有退出凭据时给出最终结果块号和进程退出码，其余为 `null`。 |
| `execution.final_url`、`execution.final_snippet` | 仅 `/api/actions` 在有最终结果时提供。摘录遵循 `snippet_chars`，`q` 也搜索最终输出。`brief` 将最终输出纳入原正文预算。 |

仅在同一可见会话内关联。原生 `exec_command` 的状态可由匹配的 `write_stdin` 最终退出码确定。对于 `exec` 和 `wait` 包装脚本，内层进程退出码单独展示，不能替代脚本本身的状态或证明某项测试通过。脚本提示仅作为关联线索。无法识别的复合轮询、超过 262144 字符的 JSON 封装和缺失的结果应回查原文。

### 开销核查优先级

`GET /api/waste?view=priority&sid=<sid>` 在分页前按会话与结果块合并同一位置的多种原因。默认的 `view=observations` 仍可逐项查看。两种视图均将跨压缩边界的重复项单列在后，组内按估算累计携带量降序。优先级视图不返回原命令或文件路径的 `target` 字段。

- `reasons`、`basis`、`suggestion` 给出触发条件和核查建议。`url`、`request_url`、`previous_url`、`previous_request_url` 和 `uses_url` 回查本次、前次和携带调用。缺少对应块时为 `null`。
- 大返回的 `line_sample` 最多读取前 131072 个字符，排除末尾残行。去除两端空白不足 12 个字符的行不参与匹配。按未修剪的整行精确比较，仅统计首次之后的重复部分，不保存行内容。重复至少 3 行且达到样本字符数的四分之一时建议先聚合核查。
- `compaction_idx` 是两次记录之间的首个压缩边界。重复技能目录的 `invocation_count` 仅计算下一份目录或压缩前、时间范围内可见且与目录名称精确匹配的 Skill 请求。未找到可验证匹配时为 `null`，不能推出未使用。插件推荐和附件也不推断调用次数。
- `meta.observations` 为命中总数，`unique_blocks`、`usage_carry_tokens` 在所选会话内按块去重。`missing_results`、`skipped_lines`、`multipart_sessions` 提示缺失。估算只计有正输入用量的调用，无法直接换算为可节省费用。

### 用量前后对照

`GET /api/compare?ws=<目录>&ws_mode=here&from=2026-12-20&to=2026-12-26` 取 12 月 20 至 26 日作为观察期，与 12 月 13 至 19 日对照。日期按本机自然日闭区间处理。两个日期均必填，还需传 `ws` 或 `sid`。支持 `src`、`exclude_sid`、`max_sessions`、`fresh=1`。查询未指定范围或日期有误返回 400，隐藏或不存在的 SID 返回 404。

- `data.before`、`after` 为前期和观察期，`delta` 为观察期减前期。`calls` 是调用数，`usage_calls` 是有正输入记录的调用数，`missing_usage` 为两者之差。输入 `pin`、命中 `hit`、未命中 `miss` 由实际记录汇总。`pin_per_call`、`miss_per_call` 的分母是 `usage_calls`，`miss_rate` 是未命中占输入的比例。缺少可比用量时均值、比率或差值返回 `null`，终端用“—”表示，比例差换算成百分点。
- 命令按发起日计入。只有同一会话内前一次完全相同的 Shell 命令已经返回失败，才将本次请求计为 `retries`。上次失败可以早于观察期，结果未返回的并发请求不计。失败依据为文本推断的重试另计入 `heuristic_retries`。只有未知状态时不据此判断优化前后差值。
- 每期 `retry_evidence` 最多列出 20 组 SID 与前后请求、结果块号，含失败依据和重试状态。`retry_evidence_truncated` 表示证据列表被截断。不会返回完整命令或会话正文。
- `meta.scope` 记录两期合并后的候选和实际处理数，默认最多分析最近 12 个候选。`max_sessions=0` 可放开限制。留意 `partial`、`unreadable_sessions`、`skipped_lines`、`undated_calls` 和 `undated_tool_calls`。任务量或模型有变化时，不能直接将用量差额归因于某次优化。

### MCP stdio 协议

`tt mcp --sid SID` 或 `tt mcp --demo` 使用 [MCP 2025-11-25 的 stdio 传输](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)，采用 UTF-8 的逐行 JSON-RPC 2.0 消息。它复用上述 HTTP 查询，不计入 HTTP 端点数。

客户端先发 `initialize`，核对响应版本后通知 `notifications/initialized`。随后可用 `tools/list`、`tools/call`，也支持 `ping`。工具仅返回文本块中的 JSON。协议或参数错误返回 JSON-RPC 错误。调用期间发生会话不可用、服务版本不匹配或结果超限时，按[工具协议](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)返回 `isError=true` 和简短提示。

请求每行最多 64 KiB，工具 JSON 结果最多 192 KiB。不接受客户端传入 SID、工作区、命令或 URL。真实模式每次调用重新核对公开范围，`tt_handoff` 的正文预算为 900，`tt_priority` 仅返回前 5 条。两者按字段白名单保留摘要、依据、证据块号和统计量，HTTP 接口新增的字段不会自动转发。演示模式只提供虚构交接。具体配置参阅[接入说明](USAGE.md#只读-mcp-接入)。

仅在启动时显式传入 `tt mcp --sid SID --with-wait` 时提供 `tt_wait`。默认等当前轮。可选参数 `next`（布尔值）和 `cursor`（超时的 `meta.wait_cursor` 或终态的 `meta.next_cursor`）只能提供其一，`timeout_seconds` 为 1 至 15 的整数，默认 10。返回经过筛选的等待状态、时间、编号和续等信息。等待超时是可处理的状态，工具调用本身仍可成功。会话不可用时返回 `isError=true`。没有传入提示词、启动程序、读取答复正文、允许静默或切换 SID 的参数。演示模式不提供此工具。

### 操作、成本与重复记录

- `/api/actions?sid=<sid>&operation=shell&status=failed` 支持 `tool`、`file`、`q`（工具名、参数及结果文本）、`operation=read|write|shell|other`、`status=ok|failed|unknown` 和 `snippet_chars`。`link_basis=id|order` 表示调用标识或唯一顺序候选。
- `file` 匹配工具参数和补丁中的文件路径。绝对路径需完整匹配，相对路径可按末尾的完整路径段匹配。Windows 盘符和 UNC 路径忽略大小写，POSIX 路径区分大小写。查 Shell 命令或结果里出现的文件名用 `operation=shell&q=App.tsx`。
- `status_basis=exit_code` 优先取结构化退出码，其次取终端返回头的退出码。没有退出码时，可根据测试输出推断状态（`heuristic`），证据不足则为 `none`。查看 CI 日志时，正文中的失败信息不代表查看命令执行失败。
- `/api/waste?min_tokens=2000` 提供大返回、相同读取、相同命令、连续失败和重复注入的位置。重复判定按会话比较请求及完整结果指纹，排除中间观察到文件写入的重读。`after_compaction=true` 单列。命中项可能重叠，不能相加当作节省费用。
- 两者都按 `from/to` 筛选事件日期，默认对最近 12 个匹配会话解析正文。`meta.scope.partial` 表示范围受限。`max_sessions=0` 可显式查询全部匹配会话。结果支持 `offset/limit` 分页。
- `/api/tools?view=carry` 按平台和工具统计结果块的 `est`、`max_est`、`uses`、`usage_uses`、`carry_tokens`、`usage_carry_tokens`。后两项分别是每块估算 token 乘全部携带次数、有输入 usage 的携带次数（`pin > 0`）后求和。`sid/idx` 定位最大的单块。缺少工具结果的平台可能没有对应行，参考 `meta.missing_results_by_src`。
- `/api/s/<sid>/tree` 给出本会话及其公开后代、直接父会话、深度、关联依据和 `meta.totals`。`basis=time_window` 是推断关系。`/api/analytics/aggregate?sid=<sid>&include_children=1&by=src,model` 在同一范围内分组，每个会话只算一次，其他筛选条件仍生效。未观测到父子关系时只返回自身。

压缩信息的 `coverage` 按来源区分。WorkBuddy 的 `visible_range` 依据显式替换标记重建可见区间。Codex 的 `markers` 只记录 `compacted` 事件及其后首个有 usage 的调用，`/compact` 用 `marker_only=true`、`after_idx` 标记事件位置。其余来源返回 `unknown`。无法还原替换区间时，旧块的携带次数可能偏高。

## 3 统一约定

| 项 | 约定 |
| --- | --- |
| 信封 | 成功 `{"ok":true,"data":...,"meta":{...}}`；失败 `{"ok":false,"error":"..."}` + 4xx/5xx |
| 分页 | `offset` / `limit`；`meta` 给 `total`、`offset`、`limit`、`next`（相对 URL，已保留全部其它查询参数） |
| 方法 | JSON 数据接口使用只读 `GET`。本机设置表单和停止服务使用 `POST` |
| 编码 | UTF-8，`ensure_ascii=false` |
| 并发 | `ThreadingHTTPServer`；重计算路径有锁，索引与会话全文有 LRU 缓存 |
| 写盘 | API 查询只读源数据。隐私规则和密码校验值分别写入本机配置 |

### 时间戳量纲（易错点）

| 位置 | 单位 | 说明 |
| --- | --- | --- |
| `/api/sessions[].mtime` | **秒**（float） | `os.path.getmtime`，文件最后修改时间 |
| `/api/sessions[].first_ts` | **毫秒** | 会话首条记录 |
| `/api/sessions[].days` | `YYYY-MM-DD` 字符串 | 按**每次调用真实发生日**聚合，值 `[输入 token, 调用数]` |
| `/api/sessions[].day_models` | `YYYY-MM-DD` 字符串 | 按**每次调用真实发生日**再按模型拆分的输入 token 字典 `{模型展示名: 输入 token}` |
| `/api/analytics/calls[].ts` | **Unix 毫秒** | 新端点已统一，并在 `meta.ts_unit` 声明 |
| `/api/analytics/calls[].date` | `YYYY-MM-DD` | 由 `ts` 换算，**服务器本地时区**，不是 UTC |

旧端点里秒 / 毫秒混用是历史口径；新端点全部统一为毫秒。做时间对齐时请以
`ts` + `meta.ts_unit` 为准，不要用 `mtime` 当调用时间。

---

## 4 分析宽表：`GET /api/analytics/calls`

跨会话的**调用级扁平宽表**，分析程序最常用的一张表。等价于先取 `/api/sessions`、
再逐会话调 `/api/s/<sid>/calls` 翻页（本库实测 **42 次请求 / 408 ms**），现在一次取完。

### 参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `from` / `to` | 不限 | `YYYY-MM-DD` 或 Unix 秒 / 毫秒数字；闭区间，`to` 为日期时含当天 23:59:59.999 |
| `model` | 不限 | 归一后**精确匹配**（大小写、`-`/`_` 差异忽略），例如 `deepseek-v4.1-flash` |
| `ws` | 不限 | 工作区路径**大小写不敏感子串**匹配 |
| `tool` | 不限 | 工具名**大小写不敏感子串**匹配 |
| `sid` | 不限 | 会话 id **精确匹配**，只取一个会话（与 `ws` 的子串语义不同）；不存在时返回空 `data` |
| `src` | 不限 | 数据来源平台**精确匹配**：`workbuddy` / `zcode` / `codex` / `dsh` / `antigravity`；为空表示全部平台 |
| `refresh` | `0` | `1` 强制重扫源 jsonl 并失效会话全文缓存，同时在 `meta` 给出数据新鲜度；`next` 不携带它，翻页复用已刷新的缓存 |
| `fields` | 全部 18 列 | 逗号分隔的列投影；非法列名返回 **400**（不静默忽略） |
| `sort` | 不排序 | 按任一宽表列名排序（`ts` / `pin` / `hit` / `miss` / `pout` / `credit` / `cost` / `rate` / `seq` / `sid` / `model` / `tool` 等）；非法列名返回 **400** |
| `order` | `desc` | `asc` / `desc`；仅在带 `sort` 时有效，非法值或单独传 `order` 返回 **400** |
| `format` | `json` | `json` 返回统一信封；`csv` / `jsonl` 流式导出附件（见下）；其它值返回 **400** |
| `offset` / `limit` | `0` / `200` | `limit` 上限 **500**（导出模式上限为 **100000**，默认导出全部匹配行），超出自动夹取 |

非法 `from` / `to`、`from > to`、非法 `fields` / `sort` / `order` / `format` 都返回 400 + 错误信封。

**CSV / JSONL 导出**（`format=csv|jsonl`）：响应采用 `Transfer-Encoding: chunked` 流式发送，
`Content-Disposition: attachment; filename="token-trace-calls-<时间>.<csv|jsonl>"`，
并带 `X-Total-Count`（筛选后总行数）、`X-Export-Count`（本次导出行数）、
`X-Export-Truncated`（`true`/`false`）、`X-Export-Max`（导出上限 100000）。
CSV 为 UTF-8 带 BOM、首行表头（顺序与 `fields` 一致）、`null` 写空串、布尔写 `true`/`false`、
换行 `\n`；JSONL（`application/x-ndjson`）每行一个 JSON 对象，字段与 `fields` 投影一致。
文本单元格以 `=` / `+` / `-` / `@`（或前置空白后接这些字符）开头时，会加单引号 `'` 前缀防公式注入；
数值列与布尔不受影响。
导出仍先做完整参数校验，非法参数返回普通 400 JSON 错误信封；默认不传 `limit` 时导出全部匹配行
（最多 100000 行，超出用 `X-Export-Truncated: true` 标明，可用 `offset`/`limit` 分批取）。

排序结果稳定（同值保持默认遍历顺序），`null`（如 `pin=0` 时的 `rate`）无论升降序都排在
**最后**（`meta.sort_nulls="last"`）；`meta.sort` / `meta.order` 回显生效参数，`meta.total`
与 `limit` 无关。不带 `sort` 时保持原有的会话 / 调用顺序且仍只物化当前页；带 `sort` 时
需要遍历过滤后的全部行（紧凑元组）再排序取页。

### 返回示例

```json
{
  "ok": true,
  "data": [
    {
      "sid": "b8bcd5a3-...", "seq": 1, "ts": 1789031263099,
      "date": "2026-11-09", "model": "DeepSeek-V4.1-Flash", "tool": "Bash",
      "pin": 123456, "hit": 120000, "miss": 3456, "pout": 812,
      "credit": 0.19, "rate": 0.9736, "turn": 1,
      "ws": "/home/linwei/work/order-service",
      "is_sub": false, "root": ""
    }
  ],
  "meta": {
    "total": 7891, "offset": 0, "limit": 200,
    "next": "/api/analytics/calls?offset=200&limit=200",
    "ts_unit": "unix_ms", "date_tz": "server local time",
    "fields": ["sid", "seq", "..."],
    "sort": null, "order": null, "sort_nulls": null,
    "model_key": "providerData.model（全库统一展示名）",
    "indexed_at": 1794405689.698,
    "source_mtime_max": 1794405684.608,
    "data_as_of": "2026-11-11 22:01:24",
    "refreshed": false
  }
}
```

**实现要点**：过滤下推到会话级（用 `first_ts`/`mtime` 保守区间跳过整段无关会话），
且**只物化 `[offset, offset+limit)` 这一段**。因此序列化开销随 `limit` 走、不随全库调用数走；
`meta.total` 是过滤后的真实命中数，不受 `limit` 影响。

### 字段字典

| 列 | 类型 | 单位 | 说明 |
| --- | --- | --- | --- |
| `sid` | str | — | 会话 id（jsonl 文件名） |
| `seq` | int | — | 会话内调用序号，从 1 起 |
| `ts` | int | **Unix 毫秒** | 调用真实时间；异常/缺失为 `0` |
| `date` | str | `YYYY-MM-DD` | `ts` 的本地日期；异常为 `""` |
| `model` | str | — | 全库统一展示名；**未知模型为 `""`**（不是 `"?"`） |
| `tool` | str | — | 工具名；模型最终回答为 `"最终回答"` |
| `pin` | int | token | 输入 token |
| `hit` | int | token | 缓存命中 token |
| `miss` | int | token | `pin - hit`，未命中 |
| `pout` | int | token | 输出 token |
| `credit` | float | 积分 | 本次调用计费（WorkBuddy 平台口径） |
| `cost` | float | 元 | 按**全平台**刊例价**估算**的成本（含 WorkBuddy；是估算口径，不是账单）。实际积分看 `credit`（仅 WorkBuddy 有），两套账并列 |
| `rate` | float \| null | 0–1 | `hit / pin`；`pin=0` 时为 **`null`** |
| `turn` | int | — | 所属轮次 |
| `ws` | str | — | 工作区路径（每行冗余，宽表自包含，便于直接 group by） |
| `src` | str | — | 数据来源平台：`workbuddy` / `zcode` / `codex` / `dsh` / `antigravity` |
| `is_sub` | bool | — | 是否子代理会话（`agent-*` 或带 `isSubAgent` 标记） |
| `root` | str | — | 父会话的 `rootRequestId`；主会话为 `""` |

`meta` 里另有四个新鲜度字段：`indexed_at`（索引上次重建的 Unix 秒）、
`source_mtime_max`（索引覆盖到的最新源文件 mtime，Unix 秒）、
`data_as_of`（`source_mtime_max` 的本地时间，人可读）与 `refreshed`（本次是否强制刷新）。
两者相差过大说明源数据已追加而索引尚未重建，取数前加 `refresh=1`。
`/api/sessions` 也新增 `hit` / `miss` / `rate`（`pin=0` 时 `rate=0`，不是 `null`）。

### 服务端分组聚合：`GET /api/analytics/aggregate`

把宽表的 `groupby().sum()` 下推到服务端一次遍历完成，避免客户端翻完所有分页再聚合。
`data` 是分组结果数组，每行 = 分组维度键 + 指标字段；`meta.totals` 是过滤后的全量合计。

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `by` | `day,model` | 逗号分隔分组维度：`day` / `week` / `hour` / `model` / `ws` / `tool` / `src` / `is_sub`；重复或非法维度返回 **400** |
| `from` / `to` | 不限 | `YYYY-MM-DD`（服务器本地时区）或 Unix 秒 / 毫秒数字，按**调用 `ts`** 过滤（闭区间，与 `/api/analytics/calls` 一致；不同于 `/api/stats` 按会话 `mtime` 筛整段会话） |
| `model` | 不限 | 按模型归一键匹配（`canon_model`，展示名忽略大小写与 `-`/`_`） |
| `ws` / `tool` | 不限 | 小写子串匹配工作区路径 / 工具名 |
| `src` | 不限 | 平台精确匹配 |
| `sid` | 不限 | 精确匹配单个会话；命中隐私会话返回 **404** |
| `include_children` | `0` | 传入 `sid` 时可选 `1`，合并公开的子代理调用 |
| `is_sub` | 不限 | `1/0/true/false` 筛选子代理会话；`any` 或留空=不筛 |
| `billed_only` | `0` | `1` 时只统计 `credit > 0` 或 `cost > 0` 的计费调用；其它值返回 **400** |
| `offset` / `limit` | `0` / `200` | 对排序后的分组分页；`limit` 上限 **1000** |
| `refresh` | `0` | `1` 时重扫并跳过聚合读缓存 |

指标字段（每行与 `meta.totals` 同结构）：`calls` / `pin` / `hit` / `miss` / `pout` /
`credit` / `cost` / `unpriced` / `rate` / `avg_pin`。
`unpriced` 是无法按刊例价定价（`cost=0`）的调用数；`rate = hit / pin` 在 `pin=0` 时为
`null`，`avg_pin = pin / calls` 在 `calls=0` 时为 `null`；`credit` / `cost` 保留 6 位小数。

分组键格式：`day` 为 `YYYY-MM-DD`、`week` 为所在周**周一**日期（`meta.week_start="monday"`）、
`hour` 为 `YYYY-MM-DD HH:00`（本地时间）、`model` 为全库统一展示名、`is_sub` 为布尔。
各行按分组键元组**字典序升序**。

`meta` 除 `by` / `offset` / `limit` / `total_groups` / `has_more` / `truncated` /
`fields` / `units` 外还包含：

- `totals`：过滤后的全量合计，**不受 `limit` 截断影响**（即使 `truncated=true`）。
- `scope`：回显全部筛选条件与时间口径；`call_time_filtered: true`、
  `session_time_filtered: false`，并注明与 `/api/stats` 的差别。
- `fallback_sessions` / `degraded`：索引缺少列式调用行的会话会回退解析全文并计入
  `fallback_sessions`，非 0 时 `degraded=true`（合计仍准确）。
- `ts_unit: "unix_ms"`、`date_tz`、`hour_format`、`model_key`，以及
  `indexed_at` / `source_mtime_max` / `data_as_of` / `refreshed` 新鲜度字段。
- 聚合结果按「参数 + 会话快照身份 / 会话数」缓存（LRU 24 条），`refresh=1` 跳过读缓存。

```json
GET /api/analytics/aggregate?by=day,model&limit=2
{
  "ok": true,
  "data": [
    {"day": "2026-12-16", "model": "DeepSeek-V4.1-Flash", "calls": 12, "pin": 34000, "hit": 30000, "miss": 4000, "pout": 1200, "credit": 2.1, "cost": 0.42, "unpriced": 0, "rate": 0.8823529411764706, "avg_pin": 2833.3333333333335}
  ],
  "meta": {"by": ["day", "model"], "total_groups": 5, "offset": 0, "limit": 2, "has_more": true, "truncated": true, "totals": {"calls": 54, "pin": 54000, "hit": 48000, "miss": 6000, "pout": 2400, "credit": 12.34, "cost": 10.602705, "unpriced": 0, "rate": 0.8888888888888888, "avg_pin": 1000.0}, "units": {"calls": "count", "cost": "CNY (list-price estimate)", "...": "..."}, "scope": {"time_field": "call ts (server local date, inclusive)", "call_time_filtered": true, "session_time_filtered": false}, "fallback_sessions": 0, "degraded": false}
}
```

在 `by` 维度里含 `week` 时，同时按周一汇总；`hour` 适合排查短时突发。只要总量统计，
可以直接读 `meta.totals` 而不分页。

### 逐块 / 逐调用排行导出：`GET /api/rank`

`/rank` HTML 页的 JSON 对应端点，复用同一套排行索引、筛选与缓存，但行对象由独立的
格式化层输出（不拼 HTML），适合导出「最贵 / 最常被携带的块」与「单次调用 token 排行」。

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `what` | `block` | `block`（上下文块）或 `call`（模型调用）；非法值返回 **400** |
| `sort` | `token` | 块：`token` / `count`（被携带次数）/ `product`（token×次数）；调用：`token`（合计）/ `in` / `out` |
| `order` | `desc` | `asc` / `desc`；正序时用量为 0 的行压到末尾，数量见 `meta.zero_rows` |
| `k` | 不限 | 逗号分隔多值筛选（块按种类 `tool_result`/`injected`/`user`/`tool_call`/`assistant`，调用按模型归一键如 `deepseek-v4.1-flash`）；可同时传多个取并集，非法值返回 **400** |
| `from` / `to` | 不限 | `YYYY-MM-DD` 本地日期闭区间，按块写入时间 / 调用时间筛选；非法日期或 `from > to` 返回 **400** |
| `cx` | `0` | 块排行默认排除「压缩摘要」块；`cx=1` 纳入；其它值返回 **400** |
| `src` | 不限 | 平台精确匹配 |
| `offset` / `limit` | `0` / `100` | `limit` 上限 **500** |
| `refresh` | `0` | `1` 时重扫源索引并跳过排行缓存的旧结果 |

块排行每行字段：`rank`（全局 1 起名次）、`sid`、`title`、`idx`（块号）、`kind`、`label`、
`ts`、`day`、`est`（估算 token）、`users`（被携带次数）、`product = est * users`、
`metric`（当前排序键对应值）、`share`（`metric / meta.totals.max_metric`，0–1）、`src`。
调用排行每行字段：`rank`、`sid`、`title`、`seq`、`model`、`model_key`（归一键，供 `k=` 使用）、
`tool`、`ts`、`day`、`pin`、`pout`、`total = pin + pout`、`turn`、`metric`、`share`、`src`。

`meta` 含 `what` / `sort` / `order` / `k`（规范化后的列表）/ `from` / `to` / `cx` / `src`、
分页 `total` / `offset` / `limit` / `next`（`next` 保留全部筛选与排序参数）、`zero_rows`、
`totals`（块：`blocks` / `archived_tokens` / `carried_tokens` / `carried` / `max_metric`；
调用：`calls` / `tokens` / `pin` / `pout` / `max_metric`）、`units`、`ts_unit`、
`date_tz`、`indexed_at` / `source_mtime_max` / `data_as_of` / `refreshed`。

> **冷请求说明**：首次访问某个 `(what, sort, order)` 组合时，服务端需要构建全库排行行
> 并对全库排序（真实大库实测 `rank_rows` 约 0.25 s、块排序约 0.41 s、调用排序约 0.17 s），
> 之后翻页、换筛选或切回相同参数都命中缓存（毫秒级）；`limit` 只控制返回行数，不减少
> 首次构建成本。`meta.total` 是筛选后的全量行数。

### 机器可读字段字典：`GET /api/schema`

无需再翻文档猜列类型与单位：一次返回所有主要数据集的字段字典与 API 端点清单。

- `api_version`、`ts_unit`（`unix_ms`）、`date_tz`（`server local time`）
- `fields.analytics_calls.columns`：宽表 18 列，每列含 `type`（`str`/`int`/`float`/`bool`）、
  `unit`（如 `tokens` / `CNY (list-price estimate)` / `ratio 0-1`）、`nullable`、`desc`；
  另给 `sortable` 与 `filterable` 参数列表
- `fields.analytics_aggregate`：`dimensions`（各维度类型与格式）、`metrics`（指标类型、
  单位与 `nullable`，与 `meta.units` 一致）、`filterable` 参数列表
- `fields.rank.block` / `fields.rank.call`：`/api/rank` 两种对象的行字段字典
- `fields.stats.units`：`/api/stats` 的字段量纲表
- `endpoints`：全部 JSON 端点的 `route` 与 `doc`（由 `ROUTE_SPEC` 生成，与 `/api` 页同步）

字段字典是静态契约，随端点字段变更同步更新；自检逐项校验它与代码常量及实际返回一致。

---

## 5 取数示例

### 翻完整个结果集

```python
import requests

BASE = "http://127.0.0.1:8765"
url, params = BASE + "/api/analytics/calls", {"from": "2026-11-01", "limit": 500}
rows = []
while url:
    r = requests.get(url, params=params, timeout=60).json()
    if not r["ok"]:
        raise RuntimeError(r["error"])
    rows += r["data"]
    nxt = r["meta"].get("next")
    url, params = (BASE + nxt if nxt else None), None   # next 已含全部参数
print(len(rows), "rows / total", r["meta"]["total"])
```

### 直接读成 DataFrame 并聚合

```python
import pandas as pd

df = pd.DataFrame(rows)
df["dt"] = pd.to_datetime(df["ts"], unit="ms")
by_day   = df.groupby("date")[["pin", "hit", "pout", "credit"]].sum()
by_model = df.groupby("model").agg(
    calls=("seq", "size"), hit_rate=("hit", "sum"),
    input_tokens=("pin", "sum")).assign(
        hit_rate=lambda x: x.hit_rate / x.input_tokens)
```

也可用 `fields=ts,model,pin,hit,pout,credit` 做列投影，减少传输量。

---

## 6 其余端点

按用途分组，完整清单与实时说明见服务的 `/api` 页（由 `ROUTE_SPEC` 单一事实源自动生成，
与分发、自检同步）：

| 组 | 端点 |
| --- | --- |
| 全局 | `/api/health`（含可选 `index_cache` 状态）、`/api/sessions`（支持筛选 / 分页 / 投影，见下）、`/api/stats`（支持 `src` / `ws` / `from` / `to` 会话级筛选，`meta.units` + `meta.scope`，见下）、`/api/tools`（支持 `src`） |
| 分析 | `/api/analytics/calls`（跨会话扁平宽表，支持 `format=csv\|jsonl` 流式导出，见第 4 节）、`/api/analytics/aggregate`（服务端分组聚合，见第 4 节）、`/api/rank`（逐块 / 逐调用排行 JSON，见第 4 节）、`/api/schema`（字段字典，见第 4 节） |
| 单会话 | `/api/s/<sid>`、`/api/s/<sid>/diagnose`（诊断）、`.../calls`、`.../calls/<seq>`、`.../turns/<n>`、`.../trend`、`.../compact` |
| 上下文块 | `/api/s/<sid>/calls/<seq>/context`、`.../blocks/<idx>`、`.../blocks/<idx>/users`、`.../blocks/<idx>/find` |
| 输出 | `/api/s/<sid>/outputs/<seq>` |
| 检索 | `/api/search`（支持 `limit` 默认 80 / `per` 单会话上限默认 4、`0` 不限 / `from`、`to` 按会话 `mtime` 筛选 / `src`）、`/api/find`（支持 `from`、`to`、`src`） |

`call_brief()` 返回的 `model` 是**全库统一展示名**：早期版本直接用客户端原始写法，同一模型
会出现三种大小写；没有模型名的调用返回空串而不是 `"?"`。按 `model` 分组不会裂成多份。

另外 `/api/stats` 多一个 `costly_blocks` 数组（最多 20 条，元素含 `sid` / `idx` /
`kind` / `label` / `est` / `users` / `cost` / `carry_tokens`）：`est` 是**估算** token，
`users` 是携带过该块的调用数，`usage_uses` 和 `usage_carry_tokens` 只计 `pin > 0` 的记录。`cost = est * users`，`carry_tokens` 是同一数值的
自解释别名（`cost` 在这里是 token·次，**不是**元，别和顶层的 `cost` 混淆）。
它排的是「重复携带的累计量」，不是账单；
块原文接口附带 `ts`，反查 `/users` 的 `meta.uses` 和 `meta.usage_uses` 统计完整范围。`/rank` 页面另提供对应的 JSON 导出 `/api/rank`（见第 4 节）。

`/api/stats` 另给出成本三段拆分：`cost_fresh`（未命中输入）/ `cost_cache`（缓存命中读取）/
`cost_out`（输出），三者之和等于 `cost`。命中率 96% 时缓存读仍可能是主要开销。

同一次计算还给出 `tools`：以工具名为键的字典，每项含 `calls` / `pin` / `hit` / `pout` /
`fresh` / `cost`。`fresh = pin - hit`（未命中输入），`cost` 为元。工具名已归一：并行调用
记成 `Bash×2` 的并入 `Bash`，`tool` 为空与字面量 `最终回答` 合并成 `最终回答`。
它按工具归因未命中输入，与 `/stats` 页面上那张折叠表同源。

### `/api/stats`：会话级筛选与 `meta.units`

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `src` | 全部 | 平台精确匹配（`workbuddy` / `zcode` / `codex` / `dsh` / `antigravity`） |
| `ws` | 不限 | 工作区路径**精确匹配**（不是子串） |
| `from` / `to` | 不限 | `YYYY-MM-DD` 本地日期闭区间，按**会话 `mtime`**筛选 |

非法 `from` / `to` 或 `from > to` 返回 **400** + 错误信封。筛选命中**整段会话**：
区间之外发生的调用只要属于命中会话也计入，`meta.scope` 回显 `session_filters`、
`time_field`（`session mtime`）并明确 `call_time_filtered: false`。

网页 `/stats` 使用相同的筛选条件，隐私会话汇总单列，公开 JSON 不包含它们。`/stats?public=1` 省略单列的隐私汇总。对照会话索引时可用 `/?public=1`，其日期默认按调用日解释，切到「修改日」后与会话 API 的筛选条件一致。[查看各页面的对账方法](DATA.md#首页范围与对账)。

`meta.units` 给出各字段量纲（`tokens` / `chars` / `count` / `ratio 0-1` /
`points (WorkBuddy only)` / `CNY (list-price estimate)`）；嵌套字段用 `tools.*.cost`、
`cold[].ts`、`costly_blocks[].cost` 这类路径表示（其中 `costly_blocks[].cost` 是
token×携带次数的估算，**不是元**）。

### `/api/sessions`：筛选、分页与投影

`data` 始终是会话摘要的 **list**，分页元信息放在 `meta`（`total` / `offset` / `limit` /
`has_more` / `compact` / `fields`），兼容旧调用方。

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `src` | 全部 | 平台精确匹配（`workbuddy` / `zcode` / `codex` / `dsh` / `antigravity`） |
| `from` / `to` | 不限 | `YYYY-MM-DD` 本地日期闭区间，按**会话 `mtime`**筛选（与 `/search`、`/find` 一致，不是调用时间） |
| `ws` | 不限 | 工作区路径**精确匹配** |
| `model` | 不限 | 按**会话主模型**的归一键匹配（`canon_model`，忽略大小写与 `-`/`_`） |
| `compact` | `0` | `1` 时每条去掉 `days` / `day_models`；与 `fields` 同用时以 `fields` 为准 |
| `fields` | 全部公开字段 | 逗号分隔投影白名单，`id` 始终保留；非法列名返回 **400**（不静默忽略） |
| `offset` / `limit` | `0` / `0`（返回全部） | 保持旧行为：不传 `limit` 全量返回；传 `limit` 时上限 **500**，超出夹到 500 |

非法 `from` / `to`（非 `YYYY-MM-DD`）、`from > to`、非法 `fields`、负数或非数字的 `limit` 返回 **400** + 错误信封，不静默忽略筛选。
公开会话的 `cost` 与 `/api/stats` 的 `cost` 同口径（逐调用刊例价汇总，含 WorkBuddy 在内的全平台估算）。

公开字段白名单：`id`、`ws`、`src`、`title`、`model`、`models`、`agent`、`is_sub`、`root`、
`first_ts`、`agent_calls`、`agent_reqs`、`mtime`、`source_bytes`、`days`、`day_models`、
`turns`、`calls`、`credit`、`pin`、`pout`、`hit`、`miss`、`rate`、`skipped`、`meta_ok`、`cost`。

### `/api/s/<sid>/diagnose`：会话诊断

零副作用诊断接口，回答「最近一次调用的缓存命中率比上一次掉了吗、是不是冷启动、压缩前后对不对」。

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `detail` | `0` | `0` 纯内存直出（**0 次 `STORE.get()`**）；`1` 才解析全文，追加压缩校验表与骤降点新增块估算 |

返回 `data` 主要字段：

- `session`：与 `/api/sessions` 同口径的公开会话字段（已去掉 `days` / `day_models`）。
- `stats`：`calls` / `turns` / `blocks` / `chars` / `pin` / `hit` / `miss` / `pout` / `credit` /
  `cost` / `rate` / `avg_pin` / `unpriced` / `visible_peak` / `compactions` / `cost_fresh` /
  `cost_cache` / `cost_out`；`digest` 缺失时后 8 项为 `null`，不现算全文。
- `cache`：`last_seq` / `prev_seq` / `last_model` / `last_rate` / `prev_rate` / `delta` —— 最近
  两次**计费调用**（`pin > 0`）的 `hit / pin` 与差值；不足两次时为 `null`。
- `cold_calls` / `cold_total`：摘要中的冷启动骤降调用（最近 20 条 + 总数）；`top_calls` /
  `top_blocks` / `costly_blocks` 同 `/api/stats` 摘要字段。
- `data_quality`：`digest`（摘要就绪）、`rows_c`（索引行表就绪）、`full`（是否解析全文）、
  `store_get`（本次实际 `STORE.get()` 调用次数，`detail=0` 恒为 0）、`degraded`（`digest`
  或 `rows_c` 缺失时为 true，对应字段给 null / 降级值而不是伪装成完整数据）。
- `detail=1` 会解析该会话全文一次（大文件首访约 1 s 级），只适合按需诊断，不要当成毫秒级接口循环调用；
  追加：`compaction_view`（`compact_rows` 压缩校验表）与 `drop`
  （最近一次骤降/计费调用：相对上一次计费调用**新增块**按块 `e` 降序取前 3，
  `estimated=true`；调用级 miss 无法逐块严格归因）。

---

## 7 已知口径与坑

1. **宽表 `total` 与 `/api/sessions` 的 `calls` 求和不相等**（某次实测 7,891 vs 5,482，
   数据会持续增长）。索引里的 `calls` 只数「有 `prompt_tokens` 的 function_call」；
   宽表还包含 1,821 条「最终回答」和 588 条无 token 的调用。跨端点对数前先确认口径。
2. **`rate` 可能为 `null`**，pandas 里记得 `fillna(0)` 或先过滤 `pin > 0`。
3. **`from`/`to` 是服务器本地时区**，跨时区部署需要在客户端自行换算成毫秒传参。
4. **`limit` 上限 500**；单页 500 行本机实测（2026-12-22）宽表 **181 KB**、`/api/sessions`
   **232 KB**，比当前首页（约 79 KB）还大。200 KB 的自检上限 **只约束 HTML 路由**，
   API 不受限——但仍建议分页，别一次拉全量。
5. **无 CORS、默认 loopback**；浏览器 BI 直连不通，非本机绑定必须配 `--token`。
6. **模型名是展示名**（`DeepSeek-V4.1-Flash`），不是底层 ID；需要稳定机器键时
   自行做 `lower()` + 把 `-`/`_`/空格折叠。
7. 服务**只读**：数据由 WorkBuddy 写入 `~/.workbuddy/projects/**/*.jsonl`，
   本服务不会修改、整理或删除源文件。
8. **`refresh=1` 修的是「全文缓存陈旧」，不是两端点的口径差**（口径差见第 1 条）。
   `/api/sessions` 的 `hit` / `miss` / `rate` 与它的 `pin` / `pout` / `calls` 同口径
   （只数有 `prompt_tokens` 的 `function_call`）；宽表还包含「最终回答」和无独立
   usage 的调用。要对齐，宽表需过滤 `tool != "最终回答"` 且 `pin > 0` 后再聚合。
9. **活跃会话可能持续写入**。读取最新正文时使用 `fresh=1`。来源签名发生变化后，详情和检索缓存随版本更新。

---

## 8 规划中（尚未实现）

原规划的时间序列 / 分组聚合由 `/api/analytics/aggregate` 提供，`/api/rank` 与
`/api/schema` 及宽表 `format=csv|jsonl` 流式导出均已实现（见第 4 节），暂无待实现端点。

---

## 9 扩展性：是否需要落盘

结论：写入寿命不是约束，余量很大；内存也有硬上界，不是当前瓶颈；真正值得落盘解决的
是冷启动全量扫描。

### 9.1 内存里到底放了什么（本机实测，2026-12-22）

| 项 | 实测 | 说明 |
| --- | --- | --- |
| 源数据 | **575 MB** / 327 个 WorkBuddy jsonl | WorkBuddy 写的，**只读**；另有外部源会话（Codex 18 / Antigravity 60 / ZCode 13），全量索引共 418 个条目 |
| 会话索引对象（全量） | **21.6 MB**（418 个条目，约 53 KB/会话） | 轻索引字段（摘要标量 + `days` + `models`）只占约 1.1 MB（2.7 KB/会话）；其余是 `digest` 4.5 MB、`rows_b` 10.9 MB、`rows_c` 4.4 MB、`uses` 0.5 MB、`bloom` 0.4 MB |
| 服务常驻 `rss` | **75 MB**（刚就绪、尚未大量预热时） | 页面访问把会话全文填进 LRU 后上升（每会话约 1.5 MB，上限由缓存容量决定）；大头是 `STORE._cache` 里的**会话全文**（输出段、上下文块）；检索本身不再往 LRU 里塞全文 |
| 缓存容量 | `cap = max(32, min(会话数+8, 预算 / 1.8 MB))` | 预算 = min((可用内存 − 512 MB) × 50%, 物理内存 × 25%)，`--cache-mb` 可封顶；探测失败退回 256。本机 16 GB 实测预算随可用内存波动在 2.7–3.4 GB 之间，当前 `cap=451`（会话数 + 8 封顶） |
| 扫描耗时 | 轻索引 **7.0 s** / 全量 **13–18 s** | 8 核本机、当时负载约 6–14（`scan_all(light=True)` / `scan_all(force=True)`）；首页先出轻索引，全量转后台 |
| 启动后查询 | 热态 `/` 15 ms、`/stats` 16 ms、`/api/sessions` 2.5 ms | 全走内存；冷请求按扫描/解析成本另计 |

所以「数据多了全放内存」并不准确：全量索引约 21.6 MB（约 53 KB/会话，随会话数线性增长，
但远小于会话全文），全文缓存的**条目数由设备内存预算决定**（16 GB 按 3.4 GB 预算折算约 1880 个
名额，8 GB 约 1100 个，实际还受会话数 + 8 封顶），超出预算才退化为 LRU（代价是 `/stats`
重新解析超出部分），**不会无限增长**；探测不到内存时退回 256 的保守上界。

检索还多一份**行前缀缓存**：`LINE_CACHE` 存每个 jsonl 的「行起点 + 该行之前已有多少块」，
整库 112k 行约 **1.3 MB**，与 LRU 完全解耦。它只与文件内容有关（按 `(mtime_ns, size)` 失效），
所以低内存机器也能一直留着；有了它，`/find` 才能只解码命中行还给出精确块号。
启动后由后台线程 `warm-lines` 预先填好，首次检索不必付这 1.8 s。

`/find`、`/api/find` 与 `search?scope=blocks` 走**行级路径**：字节扫定位候选行 → 只解码
候选行 → 块号由前缀和推出。外部源（`<src>://` 伪路径）与含 `<> & /` 等会被额外转义的
关键词退回整份解析。两条路径的结果**逐字段一致**（`idx` / `href` / 分片 / 命中数 / 片段），
URL 与列表语义不变。

### 9.2 硬盘写入寿命

若只落一份**派生索引快照**（纯摘要 / 索引行，不含会话全文）：

- 磁盘体量（2026-12-22 实测）：只存轻索引字段约 **0.27 MB**（zlib 后 0.21 MB）；
  含 `digest` / `rows_b` / `rows_c` / `uses` / `bloom` 的全量条目约 **11.1 MB**（zlib 后 3.9 MB）
- 近 7 天源数据新增 85.8 MB（36 个文件，日均 12.3 MB，由 WorkBuddy 写入）；日均约 5 个新会话
- 按每天重写一次全量快照（3.9 MB）估算 ≈ **1.4 GB/年**；只落轻索引则 ≈ **76 MB/年**
- 保守取消费级 SSD 的 TBW = 100 TB：`100 TB / 1.4 GB ≈ 7 万年`；即便每天写 10 MB
  （约当前 2.5 倍），也有约 2.7 万年

**追加写入 + 读为主对 SSD 寿命的影响可以忽略。** 真正需要考虑的是下面这些工程约束，
它们跟「磨损」无关。

### 9.3 查询缓存落盘的影响

默认仍严格零写盘，API 查询本身不写盘。v2.1.18 起提供可选 `--cache-db` /
`TRACE_INDEX_CACHE`（`/perf` 页或命令行配置，默认关闭）：只写用户指定的单个 SQLite
缓存文件（含 WAL 临时文件），不改源数据与项目目录，写入位置受护栏限制；
`/api/health` 的 `index_cache` 汇报启用状态与计数，默认配置下 `write_files=false`。
`selftest.py` 保留默认零写盘断言，并对启用缓存的用例单独隔离与校验。

### 9.4 真正的成本：一致性与恢复

1. **源数据异步追加**：jsonl 由 WorkBuddy 随时写入，读时可能遇到写了一半的行；
   快照必须带指纹（`path` + `size` + `mtime`，最好加尾部 hash）才能判断失效。
2. **原子性**：不能就地改，要 `write temp → os.replace`；服务和独立
   `gen_trace.py` 命令行工具可能同时访问，需要文件锁。
3. **崩溃恢复**：快照带 `version` + `checksum`，损坏时要有「回退全量扫描」的兜底。
4. **隐私**：磁盘上多一份可直接读取的会话摘要（源 jsonl 本身已在磁盘，但可读性不同）。
5. **收益边界**：落盘只省**冷启动**；查询期本来就在内存，不会因为落盘变快。

### 9.5 落盘路径的落地状态

| 阶段 | 内容 | 状态 |
| --- | --- | --- |
| 0（默认） | 不写盘；索引与全文缓存按设备内存预算定容 | **当前默认** |
| 1 | 可选 `--cache-db`：独立 SQLite 文件持久化会话摘要 / Bloom / 行前缀 / n-gram 倒排表（仅存短切片哈希，不存原文），支持自动增量、手动同步与严格只读复用 | **已实现（v2.1.18，默认关闭）** |
| 2 | 可选：把宽表物化成按日分区的只读视图，供 BI 直连 | 尚未实现 |

**关键不变式**：源 jsonl 只读，会话全文不落第二份（那才是 1.5 MB/会话的大头）。
阶段 1 的写入量仍是 KB~MB 量级的派生缓存，寿命与容量都不是问题；
`/perf` 页可随时关闭并删除缓存文件，恢复默认设置即同步清理用户配置目录中的
`perf-cache.json` 并回到严格零写盘。

另外，自当前版本起：JSON 接口统一紧凑序列化（`separators=(",",":")`，体积约降 10%）；
`/static/*.css` 支持预压缩 gzip（默认开，`Vary: Accept-Encoding` 与独立 `-gz` ETag，
可通过 `/perf` 或 `TRACE_NO_GZIP=1` 关闭）；`/api/analytics/calls` 排序改用轻量元组 +
`heapq`，无排序 `format=csv|jsonl` 导出改为计数 pass + 生成器真流式输出（首字节毫秒级）。

---

## 10 变更记录

| 日期 | 变更 |
| --- | --- |
| 2026-11-09 | 新增 `/api/analytics/calls` 扁平宽表（`from/to/model/ws/tool/fields` + 分页）；`call_brief()` 模型名归一、`?` → 空串；`ROUTE_SPEC` 18 个 JSON 端点；固化自检 113 → 127 项 |
| 2026-11-09 v1.2.1 | `/api/stats` 新增 `costly_blocks`（估算 token × 被携带次数）；HTML 页面增至 19 个（新增 `/rank`，纯页面无对应 JSON 端点），JSON 端点仍 18 个；块级 `ts` / `e` 仅供 HTML 展示，原有块端点返回结构不变；自检 127 → 144 项 |
| 2026-11-10 v1.2.2 | 修正 `/rank` 的统计对象为**逐块 / 逐调用排行**（去掉按会话 / 日期聚合）：每一行就是一个上下文块或一次调用本身；新增 `k` / `from` / `to` 筛选参数（块类型 / 模型归一键 + 本地日期闭区间，可任意组合）；页面更名「筛选与排序」；种类下拉改自绘 `details` 菜单、搜索范围改 radio；声明 `color-scheme`、日期框去原生外观；`scan_all()` 改逐文件增量缓存、排行结果按 `(对象, 键)` 缓存、启动后后台预热全部会话；纯 HTML 改动，JSON 端点与返回结构不变；自检 144 → 168 项 |
| 2026-11-10 v1.2.3 | 纯 HTML 观感与筛选变化，**JSON 端点与返回结构不变**：`/rank` 的 `k` 参数由单值扩展为逗号分隔多值（种类多选，取并集），新增 `cx=1` 开关把「压缩摘要」块纳入排行（默认排除）；块类型标签按类别着色；`/stats` 双栏卡片等高；首页全库画像去掉三栏脚注、递归摘要补会话数。自检 175 → 181 项 |
| 2026-11-12 v1.2.4 | `/api/sessions` 每行新增 `hit` / `miss` / `rate`；宽表新增 `sid` 精筛参数与 `is_sub` / `root` 两列（14 → 16 列）、`refresh=1` 强制重扫并失效会话全文缓存、`meta` 新增 `indexed_at` / `source_mtime_max` / `data_as_of` / `refreshed`；`ROUTE_SPEC` 文档与 README / API.md 同步；自检 185 → 194 项 |
| 2026-11-13 v1.3.0 | 首页新增 `?src=` 平台筛选（空 / `workbuddy` / `zcode` / `codex`，仅 HTML）；会话摘要新增 `src` 与 `cost`（外部平台按刊例价估算，WorkBuddy 积分不变；2026-12-21 起口径统一为「`cost` 全平台刊例价估算、`credit` 仅 WorkBuddy 实际积分」，见文末）；`/api/stats` 返回新增 `cost` / `unpriced` / `unit_cost_miss`，`top_calls` 每项新增 `cost` 并改按成本降序，`unit_miss` 分母只取有积分的会话；Codex / ZCode 会话经 `codex://` / `zcode://` 伪路径复用既有会话 / 调用 / 块端点，URL 形状不变；JSON 端点数量与既有字段不变；自检 194 → 195 项 |
| 2026-11-17 v2.0.0.1-exp | `/api/analytics/calls` 新增 `cost`（刊例价估算）与 `src`（数据来源）两列（16 → 18 列），新增 `?src=` 平台筛选；`/rank` 与 `/tools` 补齐 `src` 平台筛选；会话详情页缓存与增量扫描保持一致；全库扫描接入并发锁；公共文本工具与时间戳转换下沉至 `core.text`；零 JS 与自适应布局优化 |
| 2026-11-17 v2.0.0.2-exp | 页眉网格布局重构与微距调优；前端手动检查更新重构为主动版本比对（有新版本在新窗口跳转 release，最新版显示比对结果页）；全站去 AI 化文案精简；自动化回归自检增至 244 项 |
| 2026-11-17 v2.0.0.3-exp | `build_deb.sh` 补打 `core/` 包（修 deb 安装后缺模块）；`core.text._ms` 支持 ISO8601、`codex.py` 复用公共实现；`/search?src=` 概览改报该平台会话数；合成演示数据补齐模型名变体 / 压缩点 token 骤降 / 跨自然日并隔离外部源；自检 244 → 245 项；本文档补 `src` / `cost` 字段与 `?src=` 参数 |
| 2026-11-17 v2.1.0 | 转正为三段式正式版；`_ver_key()` 补四位主版本 + 正式版权重位（预发布版可识别同名正式版）；DSH 适配器修 sid 父目录定位 / 输出块 / 工具名 / `day_key` / 子代理关联 / 缓存上限；`/search?src=` 概览改用友好平台名 |
| 2026-11-20 v2.1.1 | 页眉版本区互换顺序并去掉「检查更新」外链箭头；检查结果由独立页改为原页 `:target` 浮窗（四态），有新版本按钮显示「有可用更新 vX」；检查回跳跳过首页启动层；更新胶囊上下收紧；首页平台环图例按 token 降序，与单平台按模型环一致；自检 261 → 265 项 |
| 2026-11-23 v2.1.2 | JSON 端点与字段不变；价目表补入 GPT-6.2 / GPT-5.6 Terra / Gemini 3.8 Flash / Kimi K3.1 Pro / Hy3 等新模型，`codex-auto-review` 无官方按量价标 approx；修 Windows 自检的安装指引断言与 `.bat` 的 `status` 子命令；README 三张配图按当前界面重拍；自检 265 → 295 项 |
| 2026-11-27 v2.1.3 | 修复 Antigravity 活跃会话缓存不随 WAL 刷新；适配 v2.35.1 写入 `brain/<sid>/transcript_full.jsonl`，按真实 UTC 时间分日，transcript 完整覆盖时优先使用、老会话回退 gen、空模型名按 gen 调用序号补齐；价目表补 Gemini 4 Neon / Sonnet 5.5 / hy4-flash，修正 hy4-flash 前缀误匹配 12 倍价；与 v2.1.2 的价目表改动合并；JSON 端点与返回结构不变；自检 300 项 |
| 2026-11-28 v2.1.4 | DSH 工具参数取 `tool/call.data.arguments`、工具返回取 `tool/result.data.message.content[].text`（旧代码读 `data.input` / `data.content`，真实数据里这两个字段不存在，所有工具块都是空 `{}`）；工具名认领补齐 `message.toolCallId` / `message.source.callId`；JSON 端点与返回结构不变；自检 300 → 302 项 |
| 2026-11-29 v2.1.5 | `--host 0.0.0.0 --token` 下 `/shutdown` 与 `/download` 不再恒 403：同源校验在 Host 非 loopback 时以合法令牌为准，跨站 Origin 与无令牌仍拒；`--no-update-check` 的 help 与默认关闭对齐；README 修正宽表列数、分页常量、打包清单、五源表述与架构图；JSON 端点与返回结构不变；自检 302 → 310 项 |
| 2026-11-29 v2.1.6 | 文档重构：README 收敛为入口页，其余拆到 `docs/*.md`；JSON 端点与返回结构不变；自检 310 → 312 项 |
| 2026-12-14 v2.1.17 | 块行/调用行改列式存储并保持 dict 兼容视图；检索、工具统计与分析端点改走索引行；Antigravity protobuf 按字段挑选、紧凑 transcript 优先；JSON 端点与返回结构不变；自检 422 项 |
| 2026-12-17 v2.1.18 | 检索与索引优化：4 KB Bloom 预筛、行级分块早停、默认 80 条（`limit` 可调至 500）/ 单会话默认 4 条（`per` 可调，`0` 不限）与分页、外部源摘要复用、`/find` 行缓存透传；静态 CSS 同源强缓存与流式骨架动画；新增可选 `--cache-db` SQLite 持久化缓存与 `/perf` 设置页（默认关闭、严格零写盘）；移除默认后台本地 Bloom 进程池，deep 约 18.6→13.5 s；JSON 端点与返回结构不变；自检 469 项全过 |
| 2026-12-22 | 口径与边界收口：`/api/sessions[].cost` 改为与 `/api/stats` 同源的逐调用刊例价汇总（仅在索引无摘要时退回按模型占比估算），自检断言会话求和与 `/api/stats.cost`、逐调用 `pricing.cost_cny` 汇总一致；`/api/sessions` 的负数/非数字 `limit` 返回 400（不再静默夹成 0=全量），缓存改 LRU + 8 MB 总字节预算并复用 `_public_session_view()`；`/api/s/<sid>/diagnose` 的 `data_quality` 增加 `degraded`、`store_get` 改实测计数，并注明 `detail=1` 的全文解析耗时；`/api/analytics/calls` 聚合移出 `CALC_LOCK`（扫描快照前置，仅内存遍历）；首页工作区分组按实际会话数估算 `contain-intrinsic-size`（替代固定 260px）；文档计数同步为 39 条 ROUTE_SPEC（20 HTML + 19 JSON）、522 项自检 |
| 2026-12-22（第二批） | `/api/stats` 新增 `ws` / `from` / `to` 会话级筛选（`from`/`to` 按会话 `mtime` 筛整段会话，`meta.scope` 明示 `call_time_filtered: false`）与 `meta.units` 字段量纲字典；`_GS_CACHE` / `_API_STATS_CACHE` 改 OrderedDict LRU，缓存键含筛选维度；首页子代理归属改按全量公开索引计算并缓存，筛选视图保留跨筛选父子关系与父标题；自检 522 → 529 项 |
| 2026-12-22（第三批） | 收窄 `CALC_LOCK`：`global_stats`（`base` 快照外置）、`v_stats`、`/api/stats`、`tool_stats_cached`（透传 `base` 到 `tool_stats` / `_pick_src`）、`rank_rows`、`rank_sorted` 的快照与重算全部移到锁外，锁只包缓存读写并保留「对象身份 + 内容指纹」双校验；自检新增并发锁持有探测（6 项），529 → 535 项 |
| 2026-12-22（第四批） | `CallRows` 增加扫描期预计算的逐调用 `cost` 列（`array('d')`，与 `pricing.cost_cny` 同口径，旧 IPC pickle 可回退重算），`/tools`、`/api/tools`、`/api/analytics/calls`、`tool_calls` 直接读取，免去每次请求对全库 4.4 万次调用重复查定价表；自检新增逐行一致断言，535 → 536 项 |
| 2026-12-22（第五批） | 新增 `/api/analytics/aggregate` 服务端分组聚合（`by` 8 维度、`from/to` 按调用 `ts`、`model/ws/tool/src/sid/is_sub/billed_only` 筛选、`meta.totals` 不受 `limit` 截断、`meta.units`/`meta.scope`、LRU 24 条缓存；缺 `rows_c` 的会话回退全文并计 `fallback_sessions`/`degraded`）；`ROUTE_SPEC` 39 → 40 条（20 HTML + 20 JSON）；自检新增 14 项聚合断言，共 551 项 |
| 2026-12-22（第六批） | `/api/analytics/calls` 新增 `sort`（任一宽表列）与 `order`（默认 `desc`，`null` 始终排最后，`meta.sort/order/sort_nulls`），排序模式用紧凑元组收集过滤后行再稳定排序取页；`_RANK_CACHE` / `_RANK_SORTED` / `_RANK_FILT` / `_SUBAGENT_REL_CACHE` / `_OVERVIEW_CACHE` / `_HEATMAP_CACHE` 全部改为 `OrderedDict` LRU（溢出逐出最旧条目，不再整表 `clear()`），并统一由 `CALC_LOCK` 保护读写；自检新增 6 项排序 / 分页 / 非法参数 / LRU 断言，共 557 项 |
| 2026-12-22（第七批） | 新增 `/api/rank` 排行 JSON 分页（复用 `/rank` 的筛选与缓存：`what=block\|call`、`sort/order`、`k` 多值、`cx` 默认排除压缩摘要、本地日期闭区间 `from/to`、`offset/limit`、`refresh`；独立 JSON 格式化层、`meta.totals/units/zero_rows`、冷请求说明）；`ROUTE_SPEC` 40 → 41 条（20 HTML + 21 JSON）；自检新增 10 项排行断言，共 567 项 |
| 2026-12-22（第八批） | 新增 `/api/schema` 机器可读字段字典（宽表 18 列 / 聚合维度与指标 / 排行行字段的类型、单位、可空、说明，`/api/stats` 量纲表，以及由 `ROUTE_SPEC` 生成的端点清单）；自检校验 schema 与代码常量及实际返回逐字段一致；`ROUTE_SPEC` 41 → 42 条（20 HTML + 22 JSON）；自检新增 6 项 schema 一致性断言，共 573 项 |
| 2026-12-22（第九批） | `/api/analytics/calls` 新增 `format=csv\|jsonl` 流式导出：chunked 分块发送、CSV UTF-8 BOM + 表头、JSONL 每行一个对象、`Content-Disposition` 与 `X-Total-Count`/`X-Export-Count`/`X-Export-Truncated`/`X-Export-Max` 响应头，导出上限 100000 行（默认导出全部匹配行），非法 format/fields 仍返回 JSON 400 错误信封；端点计数不变，自检新增 5 项导出断言，共 578 项 |
| 2026-12-22 v2.1.19 | 正式发布：汇总本日第二批至第九批改动（`/api/stats` 会话级筛选、`CALC_LOCK` 收窄、`CallRows` 预计算 `cost`、`/api/analytics/aggregate`、宽表 `sort/order`、`/api/rank`、`/api/schema`、`format=csv\|jsonl` 导出），以及 v2.1.18 之后的界面、价目表与解析性能改动；`ROUTE_SPEC` 42 条（20 HTML + 22 JSON）；许可证改为 MITNC-1.0（source-available，非 OSI 开源）；自检 578 项全过 |
| 2026-12-22（收口） | 首页 `/` 的金额口径统一为 `_scan_acc` 快速扫（KPI / 会话行 / 工作区分组标题的估算成本改走 `session_cost()`，与同排调用/token/积分同源；`/api/sessions[].cost`、`/api/stats` 仍为 `digest` 逐调用精确汇总，JSON 契约不变）；`scripts/make_demo.py` 停止给 assistant 最终回答写 `rawUsage`（与真实 WorkBuddy 格式一致），消除演示配图里首页与统计页数据打架；三张 `docs/demo*.png` 重拍 |
| 2026-12-24 v2.2.0 | Agent 技能与启动器 / 性能升级：新增 `skills/token-trace/SKILL.md` 与 `/skill` 离线导出；`/static/*.css` 支持预压缩 gzip（`/perf` 持久化开关、`TRACE_NO_GZIP=1`）；JSON 响应改紧凑序列化、CSV/JSONL 真流式导出与排序优化；新增时间范围筛选；JSON 端点与返回结构不变，`ROUTE_SPEC` 42 条（20 HTML + 22 JSON）；真实目录自检 609 项全过 |
| 2026-12-26 v2.2.1 | 新增 `/api/s/<sid>/brief`、`/timeline`、`/tree` 三个会话子路由和 `/api/actions`、`/api/waste`。`/api/tools?view=carry` 统计工具返回的累计携带量。支持工作区筛选、增量读取和子代理合并统计。共 20 个 HTML 页面、27 个 JSON 端点。 |
