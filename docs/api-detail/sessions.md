# 会话、工具与交接

[API 总表](../API.md) · [检索](#检索与刷新) · [块内嵌图片](#块内嵌图片) · [交接](#按证据交接) · [工具](#工具执行) · [开销](#开销核查优先级) · [诊断](#会话诊断) · [轮次等待](turns.md)

## 扫描进度

普通 GET 仍返回一份 JSON。查询 `/api/actions`、`/api/waste`、`/api/compare` 或 `/api/tools?view=carry` 时可发送 `X-Token-Trace-Progress: 1`。只有响应类型为 `application/x-ndjson` 时按行读。初始行为 `{"progress":[0,null]}`，已知范围后按 `{"progress":[已处理数,会话数]}` 更新。最后两行依次是查询状态（例如 `{"status":200}`）与完整的普通 JSON 响应。流本身的 HTTP 200 只表示已连接。权限变化或中途断线时不返回部分记录。

## 会话筛选

`GET /api/sessions?sort=latest&fields=id,src,mtime&limit=3` 按最近修改时间取三条。`data` 始终为数组。`meta` 包含 `total`、`offset`、`limit`、`has_more`、`compact`、`fields`。

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `src` | 全部 | 平台精确匹配（`workbuddy` / `zcode` / `codex` / `dsh` / `antigravity` / `opencode`） |
| `from` / `to` | 不限 | `YYYY-MM-DD` 本地日期闭区间，按会话 `mtime` 筛选 |
| `ws` | 不限 | 默认精确匹配，可用 `ws_mode` 调整 |
| `model` | 不限 | 按**会话主模型**的归一键匹配（`canon_model`，忽略大小写与 `-`/`_`） |
| `compact` | `0` | `1` 时每条去掉 `days` / `day_models`。与 `fields` 同用时以 `fields` 为准 |
| `fields` | 全部公开字段 | 逗号分隔投影白名单，`id` 始终保留。非法列名返回 **400**（不静默忽略） |
| `offset` / `limit` | `0` / `0`（返回全部） | 显式分页时 `limit` 最大 500 |

无效日期、起止日颠倒、非法列名及负数或非数字 `limit` 返回 400。`cost` 按各平台逐调用刊例价估算，与 `/api/stats` 一致。

可选字段包括 `id`、`ws`、`src`、`title`、`model`、`models`、`agent`、`is_sub`、`root`、
`first_ts`、`agent_calls`、`agent_reqs`、`mtime`、`source_bytes`、`days`、`day_models`、
`turns`、`calls`、`credit`、`pin`、`pout`、`hit`、`miss`、`rate`、`skipped`、`meta_ok`、`cost`。

`days` 按调用日给出 `[输入 token, 调用数]`，`day_models` 按同一天分模型统计输入。跨天会话的最后修改日只决定它能否进入会话列表。要按调用日筛选用量，见[逐调用宽表](analytics.md#逐调用宽表)。

## 检索与刷新

**工作区**　`sessions`、`search`、`find`、`actions`、`waste`、`compare` 和 `tools?view=carry` 支持 `ws`、`ws_mode` 与 `exclude_sid`（多个用逗号），`handoff` 与 `audit` 在按工作区选候选时支持 `exclude_sid`。默认 `exact` 精确匹配，`tree` 含子目录，`contains` 忽略大小写匹配子串，`here` 选择 `ws` 最近的上级工作区。Windows 盘符和 UNC 统一斜杠、忽略大小写，POSIX 精确匹配区分大小写。同一 Windows 目录的多种写法可以合并显示，隐私规则仍按来源原路径生效。`exclude_sid` 每项支持完整 SID 或裸 UUID（大小写不敏感匹配 WorkBuddy 裸 UUID 以及 `codex-`、`antigravity-`、`dsh-`、`zcode-`、`opencode-` 前缀且 UUID 前以 `-` 分隔的形式，如 `codex-<uuid>`、`dsh-session-<uuid>`，不误配下划线紧邻的 `session_<hex>`）；显式传入非空 `exclude_sid` 时，相关端点在顶层 `meta.excluded_sids` 回显实际被排除的公开会话 ID 列表（无匹配则为 `[]`）。

**片段检索**　`/api/search?q=singleflight&kind=user,assistant&sort=latest&group=session&per=2` 按会话分组。`limit` 限制组数，`per` 限制每组命中数，分组时须为正。会话按 `mtime` 倒序，`latest` 优先取后期记录。`meta.capped_sessions` 统计达到上限的会话。指定 `sid` 且未分组时默认 `per=0`，仍受 `limit` 限制；指定 `sid` 且省略 `q` 时进入块摘要列表模式（`meta.mode=list`），支持 `kind`、`after`/`before`（含端点绝对块号）与 `offset`/`limit` 分页，不支持 `group=session`。带关键词逐块查全与翻页用 `/api/find`（支持 `after`/`before` 配合 `sid`）。

- 两个检索接口支持 `sort=latest`、`kind=user,assistant,tool_call,tool_result,injected` 的任意子集、`snippet_chars`、`time_by=event` 与 `include_guardian=1`（跨会话默认跳过 `codex-guardian` 自动审查会话，显式指定 `sid` 或 `include_guardian=1` 时纳入）。日期用 `from` / `to`，默认按会话最近修改日筛，`event` 按消息本地日期筛，缺时间的消息不参与日期区间。`kind` 只筛块。`scope=turns` 查原提问，`idx` 是轮号，`block_idx` 才是块号。`scope=all` 中同一块兼作输出时去重。
- `fresh=1` 用于上述列表、单会话端点和工具查询，跳过索引 TTL 核对来源变动。单文件未变时可复用详情；Codex 按 `_rev` 记录的已知成员分片 `os.stat` 快返（新增兄弟分片需等 TTL、`refresh=1` 或 `tt wait` 目录核对），共享库按增量签名检查。`/api/find?refresh=1` 还跳过结果缓存。宽表、排行和分组统计的 `refresh=1` 保留强制重扫行为。
- `/api/find` 拒绝非法日期。`/api/search?strict=1` 和 `/calls/<seq>/context?strict=1` 分别严格校验日期和 `state`，保留旧调用方默认行为。越界轮号和显式指定的越界输出段返回 404。没有输出段且未传 `seg` 时仍返回空列表。

## 接续与增量读取

| 请求 | 结果 |
| --- | --- |
| `/api/s/<sid>/brief?last=5&budget_chars=4000` | `dialogue` 取最近用户消息与助手回复，`actions` 摘录修改、测试和近期操作，`background` 提供早期请求和最近的压缩摘要。三组初始配额为 50%、35%、15%，未用预算会重新分配。支持 `actions=0`、`background=0`、`kind=user,assistant`、`per_turn=1`（每轮仅留末条助手回复）。预算按各项 `text` 的字符数计，元数据单列。 |
| `/api/s/<sid>/timeline?around=59&before=5&after=8` | 按原始块号顺序读附近的消息。可按 `kind` 过滤。默认正文预算 6000 字。 |
| `/api/s/<sid>/timeline?after_idx=59&limit=20&fresh=1` | 取 #59 之后的新增块。继续用 `meta.next_after_idx`，看 `meta.has_more`。`around` 和 `after_idx` 互斥，两者都省略时取末尾。 |
| `/api/s/<sid>/blocks?idxs=0,1&limit=2000&decode=1` | 批量读取 1..50 个逗号分隔块号的原文（去重保序），不支持 `around_pos`。`decode=1` 将 `tool_call` 的 JSON 参数解为 `decoded`（大块未传 `full=1` 时返回 `decoded_skipped`）。 |
| `/api/s/<sid>/blocks/<idx>?around_pos=12000&limit=600` | 围绕字符位置取一段原文，不能同时用 `offset` 或 `full=1`。同样支持 `decode=1` 解析 `tool_call` 参数。 |
| `/api/s/<sid>/calls?after_seq=33&fresh=1` | 只返回序号大于 33 的调用。`/turns/<n>` 还给出可确定的 `first_idx/last_idx`、`first_seq/last_seq`、`first_ts/last_ts`。 |

`brief` 的 `meta.last` 是每个角色的条数上限，`user_count`、`reply_count` 为可选消息总数，`truncated_rows` 计入对话、操作及背景中被截短的条目，`actions_included`、`background_included`、`per_turn`（及指定 `kind` 时的 `kinds`）回显分段开关。摘录按规则选取，`url` 指向来源块，`result_idx` 指向工具结果。`truncated` 表示只展示部分内容。`result_has_failure` 表示结果文本里有失败信息，与命令退出状态分开判断。工具执行和助手说法分开核对，最终状态由调用方根据后续记录判断。部分来源只保留了助手块，无法准确关联的回答可以通过时间线查看。

## 块内嵌图片

Codex 记录中的内嵌图片在解析前已被剥离为 `_tt_img` 元信息（工具返回保留 `input_image` 结构，用户消息显示 `[图片 ...]`），不进入 `ctx`、Bloom 与倒排索引，全文搜索也搜不到图片 base64。需要原图时按块号从主分片源文件按需读取，只支持 Codex 会话的主分片（与 `tt block` 的 `ctx` 块号一致），其他来源和非主分片不提供。

`GET /api/s/<sid>/blocks/<idx>/images` 返回该块的 `idx`、`kind`、`label`、`ts`、`count`、`truncated` 与 `images[]`。每张图给出 `i`（块内序号，从 0 起）、`kind`（`base64` 或 `url`）、`type`、`detail`、`format`、`mime`、`width`、`height`、`bytes`、`sha256`、`meta`（与 `[图片 ...]` / `_tt_img` 相同的「格式 宽x高 大小」）和 `downloadable`。可取的内嵌位图带 `url`，在同一路径加 `raw=1&i=<序号>` 返回原始二进制，`Content-Type` 按文件头识别为 `image/png`、`image/jpeg`、`image/gif` 或 `image/webp`，附 `X-Image-Sha256` 与 `Content-Disposition`。外链图（`https://...` 等）只返回 `url` 且 `downloadable=false`，服务端不代为请求。单块最多列出 50 张（`truncated=true` 表示还有更多），单张解码上限 20 MB。

- 不解析也不缓存图片字节：按块号定位主分片原始行并核对时间戳与块类型，命中后在该文件签名未变时复用进程内的字节偏移。`meta.part=main` 标明只覆盖主分片。非 Codex 会话返回空列表并在 `meta.note` 说明不支持。
- 块号与源文件核对不上返回 **409**，用 `fresh=1` 刷新会话后重试；块号或图片序号越界返回 **404**；`raw=1` 缺 `i`、序号非整数、对外链图或不可下载项请求 `raw=1` 返回 **400**；超过大小上限返回 **413**；文件头不属于上述位图格式返回 **422**。隐私与公开视图沿用会话可见性，隐藏的会话返回 **404**。
- 命令行用 `tt images SID <idx> [--save DIR]` 查看元信息或保存原图，见[使用手册](../USAGE.md#块内嵌图片)。

## 按证据交接

`GET /api/handoff?ws=<当前目录>&ws_mode=here&fresh=1` 先确定最近的公开上级工作区，再按 `exclude_sid` 和 `src` 过滤。缺 `ws`、模式非 `here` 或混入 `sid` 返回 400。

- `data.mode=empty` 表示没有匹配，不扩大范围。唯一匹配且 `offset=0` 时返回下方的 `handoff`。
- 多个匹配只返回 `data.mode=candidates`。每条候选给出 `sid`、`src`、修改时间 `mtime`（Unix 秒）、最后一次工具请求 `last` 和选择依据 `reason`。可识别时 `topic` 为最近请求的固定分类。无工具请求时 `last=null`。默认不含标题或原文。传入正数 `context_chars` 时，`preview.requests` 按新到旧给出最多 3 条请求的 `idx` 和 `text`，有余额时可附 `preview.title`。若 `main_part_only=true`，只代表主分片。整页平分预算，每条上限 160 字，单条预算为 0 时省略 `preview`。不附命令、工具输出或完整交接单。
- `meta.matched_sessions` 是筛选后的公开总数。按修改时间降序，`limit` 默认 3，范围 1 至 10。仅为当前页提取线索。翻页使用 `meta.next_offset`，保留原筛选参数。把 `limit` 设为 1 也不会自动选中多个匹配中的第一条。

`GET /api/s/<sid>/handoff?budget_chars=900&fresh=1` 直接选定会话。`data.mode=handoff` 时，用 `data.sid` 和每条记录的 `refs` 定位原文。`text` 是按规则生成的提示，`basis` 给依据，工具保留 `link_basis`、`status_basis` 和可用的 `execution`。默认（`context_chars=0`）不返回对话或日志正文、不附完整命令，结果中可能有文件名；CLI 的 `tt handoff SID`、`--here` 和 `--json` 默认传 `context_chars=1600` 以携带对话节选，并在前 3 条待验证项上附经过截断与脱敏的 `evidence_snippet`；传 `--evidence-only` 则回到 0。没有查询当前仓库和远端 CI。

| 字段 | 阅读方法 |
| --- | --- |
| `goal` | 最近用户请求的主题提示，识别不了时只给回查入口。没有合适的用户消息时为 `null`。 |
| `context.status` | 最近轮次状态：`key` 为 `completed/failed/aborted/running/waiting/unknown`，`hint` 标明依据（原生终态 `native` 或末段信号 `assistant_tail`/`user_tail`），`refs` 给依据块号。未核实时的 `reason` 可区分无原生终态信号（`no_terminal_signal`）、无轮次（`no_turn`）或快照不稳定等情况。 |
| `context.check_commands` | 固定三条当前目录只读核对命令（`git status --short`、`git log -3 --oneline`、`git diff --stat`），只是建议文本，不自动执行。 |
| `context.user_requests`、`context.last_reply` | 仅当 `context_chars>0` 时存在：最近最多 3 条非注入用户消息节选与最近请求之后的助手回复节选（每项含 `refs` 和 `text`），已剥除包装标签、折叠空白并将会话工作区绝对路径替换为 `.`。 |
| `completed` | 已观察到的差异输出、工具确认回执、正常完成未报错的补丁脚本或验证记录。区分进程退出、输出推断和脚本内的检查统计。 |
| `failed` | 曾失败的尝试（含补丁应用失败和统计到非零失败的输出报告）。只有同一命令在失败结果之后启动并通过，才用 `retry_refs` 指向复测。并行运行的另一进程不算复测。 |
| `pending` | 缺失结果、矛盾输出、改后未见复测、待核对的 CI 日志，或可见记录中未见能印证助手说法的结果（不表示未发生）。测试启动后仍有修改时，退出码 0 不能确认覆盖最后的改动。 |
| `next` | 优先关联最近请求后的操作，明确接续时可引用上一段。没有对应操作证据时可指向最近请求或答复（`goal`、`reply`），`turn` 提示先核对轮次。只给建议，不执行任何操作。 |

Codex 多分片只摘录最新已核实轮次的请求和正式答复。跨片消息用 `part`（从 1 起）和 `idx`（从 0 起）标明位置，此时 `refs=[]`，不能用该编号查主分片。`context.status.other_part=true` 提示主分片证据不能直接归属于最新轮次。无法核实来源时不补入旧对话。

对话简报也会从绝对路径提取普通源码文件名，工作区外写入单独标记。纯证据只从相对路径提取文件名。写入去重会区分不同文件，改后没有复测记录时，写入与覆盖范围可引用同一块。

「回执」只指工具或 Git 返回的确认原文（如推送范围 `To <url>` 行、`[分支 哈希]` 提交行、`Successfully edited file: <path>`、`Done`/`Success`）；仅有退出码 0 时写「写入进程正常退出，未见错误输出」，不称回执。

证据归一层只做只读静态解析，不执行历史代码，也不放宽伪造退出码的边界：

- **Codex 同步 `exec`**：没有后续轮询挂在链上（`execution.steps` 恰为 1）且脚本已 `Script completed/failed` 时，从字面量 `tools.exec_command({cmd})` 或会话中已自举证明（`store` 定义里含 `exec_command`）的包装器首参提取唯一命令；剥开 `input_text` 外壳并解出 `chunk_id` JSON 的 `output` 与 `exit_code`（只认严格 `int`，拒绝 `bool`、字符串或缺 `chunk_id` 的裸 `exit_code` 对象）。多步异步链保持原配对判定，挂在链上的轮询步不单独重复报告统计。
- **包装脚本轮询输出**：非日志读取、非链上轮询步的输出中若有唯一整行 `共 N 项检查，失败 M 项`（行首锚定，排除带块号前缀的历史摘录），列为「脚本统计输出」报告（计入通过基准或失败项），同时附一条核对脚本检查范围的 `scope` 待核对项。
- **Codex `apply_patch`**：脚本失败或出现 `apply_patch verification failed` 记入 `failed`（`kind=write`）；`Script completed` 且输出不含补丁错误时记入 `completed`（`kind=write`，标「输出推断」并写明「成功时工具无差异输出」，因新版补丁工具常返回 `{}`），并参与改后复测判断。只有工具明确返回 `Done`/`Success` 才用「工具完成回执」措辞。同文件重复写入记录只保留最新一条。
- **Antigravity（agy）**：从会话 transcript 的 `GENERIC` 记录为 `status=DONE` 的工具调用配对 `tool_result` 块（同一步内生成，块号与早停搜索保持一致）；`status=RUNNING` 是未完成快照，不配对结果，待核对项明确写「命令在记录中仍处于运行状态，未见最终结果」。JSON 参数里的 `CommandLine` 也会还原为 shell 命令用于匹配测试。
- **助手结论 `claim`**：推送类说法若已有 Git 推送范围回执支撑，不再重复挂待验证；其余写「可见记录中未见能印证该说法的结果（不表示未发生）」，不把解析器未匹配说成事情没有发生。纯只读检索会话不硬塞「仅有操作线索」占位项。

CI 日志之后若有可识别的 `git log --oneline` 调用和提交列表，`pending` 可包含 `kind=ci_revision`。它只引用本地对照材料的请求与返回，不附带提交哈希、标题或命令正文。不能由此推断 CI 的实际版本或结果。

- `budget_chars` 只计证据三栏与目标/下一步的 `text`，默认 900，范围 100 至 100000。各栏轮流选取完整条目，默认共 9 条，每增加 100 字可再列 1 条，最多 100 条。重复异步统计只保留最近一条，编号冲突最多保留两条。优先展示本轮依据，并给不同类型的操作留位置。`meta.omitted` 按栏报告去重后仍未在预算内列出的条目数（同一原因的重复出现不计为多笔待办）。
- `context_chars` 单独控制 `context` 对话节选的预算，默认 0（关闭），范围 0 至 100000；实际节选字符数记在 `meta.used_context_chars`，与 `meta.used_chars` 互不占用。CLI 的 `--lang en` 只改变显示，英文文本永不输出对话原话，只保留标签与块号。
- `meta.parts`、`skipped_lines`、`tool_results`、`last_compaction` 和 `coverage` 描述可见范围。`pre_compaction_user_idx`、`post_compaction_user_idx` 定位最近压缩前最后一条及压缩后第一条可识别的用户请求。跳过已知注入、包装和摘要，缺失为 `null`。Codex 压缩标记不占块，可能与下条请求同号。相邻请求未必属于同一任务。

### 断言核验（audit）

- `GET /api/s/<sid>/audit?context_chars=160&fresh=1` 抽取单会话最近一轮最终答复（无终态时取末尾助手消息）中的完成声明，对照可见执行证据将每条声明标注为 `verified`、`unverified`、`contradicted` 或 `stale`。`data` 包含 `mode=audit`、`sid`、`src`、`status`、`evidence_scope`（`single` 或 Codex 多分片 `main_part_only`）、`claims[]` 与 `summary`；`context_chars` 控制单条声明摘录上限（默认 160，范围 0..2000，0 表示不附摘录文本）。
- `GET /api/audit?ws=<目录>&ws_mode=here&from=&to=&src=&exclude_sid=&status=&limit=5&offset=0&max_sessions=10&context_chars=160&fresh=1` 按工作区和/或会话修改日（`from`/`to`）批量审计。必须提供 `ws` 或 `from`/`to` 之一，混入 `sid` 返回 400。`status` 可逗号分隔筛选目标核验状态；`limit` 范围 1..20（默认 5），`max_sessions` 限制单次深查会话数（1..30，默认 10）。返回 `data.mode=audit_list|empty`、`sessions[]`、`summary`，以及 `meta.matched_sessions`、`audited_sessions`、`truncated`、`next_offset` 和显式排除时的 `excluded_sids`。

## 工具执行

- `/api/actions?sid=<sid>&operation=shell&status=failed` 支持 `tool`、`file`、`q`（工具名、参数及结果文本）、`operation=read|write|shell|other`、`status=ok|failed|unknown` 和 `snippet_chars`。`link_basis=id|order` 表示调用标识或唯一顺序候选。
- `file` 匹配工具参数和补丁中的文件路径。绝对路径需完整匹配，相对路径可按末尾的完整路径段匹配。Windows 盘符和 UNC 路径忽略大小写，POSIX 路径区分大小写。查 Shell 命令或结果里出现的文件名用 `operation=shell&q=App.tsx`。
- `status_basis=exit_code` 优先取结构化退出码，其次取终端返回头的退出码。没有退出码时，可根据测试输出推断状态（`heuristic`），证据不足则为 `none`。查看 CI 日志时，正文中的失败信息不代表查看命令执行失败。

### WorkBuddy 执行证据

前台 Bash 优先使用结构化退出码，缺失时仅识别完整的 Stdout、Stderr、Exit Code、Signal 封装。后台启动请求通过同会话的唯一任务编号关联 `TaskOutput`，`execution.steps[].via=task_id`。命令必须一致，运行中、增量残片或冲突编号不能证明检查通过。

`execution.state=reported` 表示收到了完整的终态输出，`final_idx` 指向该块。检查命令紧随的 `echo EXIT=$?` 与检查汇总能互相印证时，`reported_status` 和 `reported_exit` 记录文本判断。顶层 `status_basis` 为 `heuristic` 或 `none`，历史脚本打印的数字不会被当作原生进程退出码。缺少证据时仍按块号核实。

支持从起点完整返回的 `delta` 和 `full snapshot`，从中途开始的残片仍需核查。交接会识别 `user_query` 内的用户请求、与写入目标一致的工具确认回执，以及命令与返回相符的 Git 提交、快进、推送和跟踪状态。匹配的 WorkBuddy Markdown、RST 与记忆文件回执单列，避免将记录报告误判成代码改后未复测。

性能审计场景中，若历史 Git 内容和后续测量都有指标线索，`next.kind=baseline` 会指向两组证据，仍需确认基线版本与实验条件。Git 快进起点可能与实测版本不同。所有回执与退出码只说明历史操作。重新提交、清理、推送等仍需依据当前请求和授权判断。

### Codex 异步执行

`/api/actions` 和 `/api/s/<sid>/brief` 在识别到异步启动时，为启动操作附加可选的 `execution`。顶层 `result_idx` 始终指向启动请求的直接返回。轮询仍是独立操作，不改变原始块号和调用计数。

| 字段 | 含义 |
| --- | --- |
| `execution.steps` | 从启动到轮询的有序引用。每步保留 `idx`、`result_idx` 和原始 `link_basis`。后续步骤的 `via` 为脚本单元编号 `cell_id`、进程编号 `session_id` 或脚本给出的进程编号提示 `session_hint`。 |
| `execution.state` | `pending` 表示最后一次见到运行中，`unknown` 表示无法判定结果，`ambiguous` 表示编号冲突或轮询重叠，`exited` 表示有进程退出凭据。 |
| `execution.final_idx`、`execution.exit_code` | 有退出凭据时给出最终结果块号和进程退出码，其余为 `null`。 |
| `execution.final_url`、`execution.final_snippet` | 仅 `/api/actions` 在有最终结果时提供。摘录遵循 `snippet_chars`，`q` 也搜索最终输出。`brief` 将最终输出纳入原正文预算。 |

仅在同一可见会话内关联。原生 `exec_command` 的状态可由匹配的 `write_stdin` 最终退出码确定。对于 `exec` 和 `wait` 包装脚本，内层进程退出码单独展示，不能替代脚本本身的状态或证明某项测试通过。脚本提示仅作为关联线索。无法识别的复合轮询、超过 262144 字符的 JSON 封装和缺失的结果应回查原文。

## 开销核查优先级

- `/api/waste?min_tokens=2000` 提供大返回、相同读取、相同命令、连续失败和重复注入的位置。重复判定按会话比较请求及完整结果指纹，排除中间观察到文件写入的重读；对 Codex `exec`、`wait`、`exec_command`、`write_stdin` 的指纹比较会先剥离易变的 `Wall time` / `chunk_id` 包装头（不影响展示与原文）。支持 `reason` 参数筛选（`all`、`large_result`、`repeated_read`、`repeated_shell`、`repeated_failure`、`repeated_injection`）。`after_compaction=true` 单列。命中项可能重叠，不能相加当作节省费用。
- `actions` 与 `waste` 都按 `from/to` 筛选事件日期，默认对最近 12 个匹配会话解析正文。`meta.scope.partial` 表示范围受限。`max_sessions=0` 可显式查询全部匹配会话。结果支持 `offset/limit` 分页。
- `/api/tools?view=carry` 按平台和工具统计结果块的 `est`、`max_est`、`uses`、`usage_uses`、`carry_tokens`、`usage_carry_tokens`。后两项分别是每块估算 token 乘全部携带次数、有输入 usage 的携带次数（`pin > 0`）后求和。`sid/idx` 定位最大的单块。支持 `ws`、`ws_mode`、`src`、`exclude_sid` 与 `from`/`to`（按会话修改日圈选整段会话，传入日期时在 `meta.date_basis` 标明 `session_mtime`）。缺少工具结果的平台可能没有对应行，参考 `meta.missing_results_by_src`。

`GET /api/waste?view=priority&sid=<sid>` 在分页前按会话与结果块合并同一位置的多种原因。默认的 `view=observations` 仍可逐项查看。两种视图均将跨压缩边界的重复项单列在后，组内按估算累计携带量降序。优先级视图不返回原命令或文件路径的 `target` 字段。

- `reasons`、`basis`、`suggestion` 给出触发条件和核查建议。`url`、`request_url`、`previous_url`、`previous_request_url` 和 `uses_url` 回查本次、前次和携带调用。缺少对应块时为 `null`。
- 大返回的 `line_sample` 最多读取前 131072 个字符，排除末尾残行。去除两端空白不足 12 个字符的行不参与匹配。按未修剪的整行精确比较，仅统计首次之后的重复部分，不保存行内容。对 Codex 脚本 JSON 包装（含超过 256 KB 的巨型输出与内层双层 `\n` 转义）会先在有界前缀内剥壳并还原换行再抽样，并附 `lines`、`max_line_chars`、`unwrapped` 与 `shape`（`repetitive_log` / `single_line_blob` / `json_payload` / `diff` / `text`）。建议文案按工具类型与 `shape` 区分（如文件读取工具提示行号范围与大纲，重复行至少 3 行且达到样本字符数四分之一时建议先聚合核查）。
- `compaction_idx` 是两次记录之间的首个压缩边界。重复注入按起始标签归类为 `skills_instructions`、`recommended_plugins`、`attachment`、`command_sessions`、`time_context`、`turn_aborted`、`instructions`、`environment_context`、`collaboration_mode` 或 `unknown`，不保留正文。重复技能目录的 `invocation_count` 仅计算下一份目录或压缩前、时间范围内可见且与目录名称精确匹配的 Skill 请求。未找到可验证匹配时为 `null`，不能推出未使用。插件推荐和附件也不推断调用次数。
- `meta.observations` 为所选会话全部原因的命中总数，`unique_blocks`、`usage_carry_tokens` 在所选会话内按块去重。`meta.by_reason` 按原因给出命中块数与携带估算（同一块多原因分别计入），`meta.injection_groups` 按类型汇总重复注入次数与携带量，`meta.session_pin` 与 `meta.carry_exceeds_pin` 对照实测正输入总量提示潜在高估，`meta.other_large_blocks` 单独统计达到阈值的大段 `injected` 与 `tool_call` 块（不计入 `observations`/`unique_blocks`）。`missing_results`、`skipped_lines`、`multipart_sessions` 提示缺失。估算只计有正输入用量的调用，无法直接换算为可节省费用。

- `meta.filtered` 在分页前统计当前原因筛选的 `observations`、`unique_blocks` 和 `usage_carry_tokens`。重复读取分为同段的 `repeated_reads` 与跨压缩的 `reads_after_compaction`。原有顶层汇总、`by_reason` 仍覆盖全部原因。`meta.total` 和 `after_compaction` 按筛选后的清单计数，返回条数另受 `offset/limit` 影响。
- `meta.top_sessions`、`meta.top_tools` 分别按 `sid` 和 `tool` 统计当前筛选下的去重块数 `count`、估算携带量 `usage_carry_tokens`，各取携带量最大的 5 组。注入项的 `tool` 为 `null`。CLI 最多列出前 3 组。

## 用量前后对照

`GET /api/compare?ws=<目录>&ws_mode=here&from=2026-12-20&to=2026-12-26` 取 12 月 20 至 26 日作为观察期，与 12 月 13 至 19 日对照。日期按本机自然日闭区间处理。两个日期均必填，还需传 `ws` 或 `sid`。支持 `src`、`exclude_sid`、`max_sessions`、`fresh=1`。查询未指定范围或日期有误返回 400，隐藏或不存在的 SID 返回 404。

- `data.before`、`after` 为前期和观察期，`delta` 为观察期减前期。`calls` 是调用数，`usage_calls` 是有正输入记录的调用数，`missing_usage` 为两者之差。输入 `pin`、命中 `hit`、未命中 `miss` 由实际记录汇总。`pin_per_call`、`miss_per_call` 的分母是 `usage_calls`，`miss_rate` 是未命中占输入的比例。缺少可比用量时均值、比率或差值返回 `null`，终端用“—”表示，比例差换算成百分点。
- 命令按发起日计入。只有同一会话内前一次完全相同的 Shell 命令已经返回失败，才将本次请求计为 `retries`。上次失败可以早于观察期，结果未返回的并发请求不计。失败依据为文本推断的重试另计入 `heuristic_retries`。只有未知状态时不据此判断优化前后差值。
- 每期 `retry_evidence` 最多列出 20 组 SID 与前后请求、结果块号，含失败依据和重试状态。`retry_evidence_truncated` 表示证据列表被截断。不会返回完整命令或会话正文。
- `meta.scope` 记录两期合并后的候选和实际处理数，默认 `max_sessions=0`，包含两期全部匹配会话。正数按两期合并后的会话修改时间降序截断，可能漏掉前期会话。留意 `partial`、`unreadable_sessions`、`skipped_lines`、`undated_calls` 和 `undated_tool_calls`。任务量或模型有变化时，不能直接将用量差额归因于某次优化。

服务在内存复用版本未变的命令统计和开销优先级结果。网页切换开销原因可复用同一份统计。WorkBuddy 交接候选只缓存操作分类、标识和定位编号，显示节选时按行号取原文。此统计缓存不含对话、命令正文、文件参数或工具返回，压缩数据合计上限 4 MiB，最多 512 项。会话修订、筛选时间或阈值变更会重新计算。更改隐私规则会清空缓存，之后仅重新缓存公开记录。

## 会话诊断

`GET /api/s/<sid>/diagnose` 默认 `detail=0`，只读内存中的会话摘要。`detail=1` 会解析一次全文，适合按需排查。

| `data` 字段 | 含义 |
| --- | --- |
| `session` | 与 `/api/sessions` 同口径，省略 `days` 和 `day_models` |
| `stats` | `calls`、`turns`、`blocks`、`chars`、`pin`、`hit`、`miss`、`pout`、`credit`、`cost`，以及缺 `digest` 时为 `null` 的 `rate`、`avg_pin`、`unpriced`、`visible_peak`、`compactions`、`cost_fresh`、`cost_cache`、`cost_out` |
| `cache` | 最近两次 `pin > 0` 调用的 `last_seq`、`prev_seq`、`last_model`、`last_rate`、`prev_rate` 与命中率差 `delta`。不足两次时差值为空 |
| `cold_calls`、`cold_total` | 最近 20 次冷启动骤降与总数。`top_calls`、`top_blocks`、`costly_blocks` 同 `/api/stats` |
| `data_quality` | `digest`、`rows_c` 表示摘要和索引是否就绪。`full` 表示解析全文，`store_get` 为加载次数，默认 0。`degraded` 提示缺失和降级 |
| `compaction_view`、`drop` | `detail=1` 追加压缩校验表和最近骤降或计费调用相对前一次计费调用的新增块。按估算量列前 3，不能精确归因未命中量 |

### 子会话与压缩范围

`/api/s/<sid>/tree` 给出本会话及其公开后代、直接父会话、深度、关联依据和 `meta.totals`。`basis=time_window` 是推断关系。`/api/analytics/aggregate?sid=<sid>&include_children=1&by=src,model` 在同一范围内分组，每个会话只算一次，其他筛选条件仍生效。未观测到父子关系时只返回自身。

压缩信息的 `coverage` 按来源区分。WorkBuddy、DeepSeek Harness（DSH）与 OpenCode 的 `visible_range` 依据显式替换标记（`compact-checkpoint` / `compaction` 摘要块）与 `vf` 重建可见区间。Codex 的 `markers` 只记录 `compacted` 事件及其后首个有 usage 的调用，`/compact` 用 `marker_only=true`、`after_idx` 标记事件位置。Antigravity 的 `inferred` 根据 `/compact` 用户消息或同模型 `pin` 骤降（降幅 ≥50k 且低于前值 55%）推断压缩边界并回填 `vf`。其余来源返回 `unknown`。无法还原替换区间时，旧块的携带次数可能偏高。单次调用含并行工具名列表时，`/api/s/<sid>/calls` 额外返回 `tools` 数组（`tool` 仍保留折叠标签以兼容聚合）。
