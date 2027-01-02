# 架构与实现

网页与命令行共用本机会话索引。检索一条测试命令时，索引先确定会话范围，再由会话 ID 和块号定位请求、返回及其关联调用。两个入口使用相同的原文编号。

[架构一览](#架构一览) · [会话索引](#会话索引与全文缓存) · [原文检索](#原文检索) · [交接与等待](#交接与等待) · [页面渲染](#页面渲染) · [运行环境](#运行环境)

## 架构一览

![六种本地来源经统一解析、索引和计算，生成 HTML 与只读查询结果](../figure/architecture.svg)

| 模块 | 职责 |
| --- | --- |
| `gen_trace.py`、`sources/` | 只读解析[本机记录](data.md#默认读取位置)，生成上下文块 `ctx[]` 与模型调用 `calls[]` |
| `trace_server.py` | 服务入口、会话索引、全文缓存、上下文计算与统计 |
| `server/` | `routing` 分发请求，`views` 和 `theme` 生成页面与样式，`analytics` 提供统计查询，`images` 按需读取 Codex 块内嵌图片。通过 `bind()` 绑定宿主模块 |
| `core/` | 命令行、桌面启动、权限检查、缓存管理、等待与 MCP 接入 |

WorkBuddy 直接读取 JSONL 与 `workbuddy.db`。其余来源由 `sources/bridge.py` 适配，使用 `codex-`、`zcode-`、`dsh-`、`antigravity-` 或 `opencode-` 前缀标识会话。`build()` 根据 `<src>://<sid>` 分发到相应解析器。完整模式与静态生成器共用解析和统计函数。

[查看原图](../figure/architecture.svg) · [Mermaid 源文件](../figure/architecture.mmd) · [模块目录与测试入口](maintenance.md)

## 实现要点

### 会话索引与全文缓存

1. **轻索引**　没有可复用的磁盘索引时，首页先请求 `scan_all(light=True)`。WorkBuddy 用 `scan_light()` 累加会话、模型和逐日用量。Codex 按文件读取用量，再按会话 ID 合并分片，选出提供原文和块号的文件。
2. **全量索引**　后台线程执行 `scan_all(force=False)`，复用轻索引中的外部源结果，补齐摘要 `digest`、块行 `rows_b`、调用行 `rows_c` 和携带次数 `uses`。统计、排行和工具页通过 `_deep_ev` 等待就绪。`--warm` 或 `TRACE_NO_LIGHT_INDEX=1` 可跳过轻索引阶段。
3. **增量刷新**　`Store.sessions()` 使用 60 秒有效期。首页已有索引时可先显示已有数据，再后台更新。工具栏「刷新」（`/?fresh=1`）走 `Store.fresh(light_ok=True)` 做增量核对，仅重扫变动文件并保留未变缓存；设置菜单「重新扫描本地会话」（`/?refresh=1`）强制清空外部源解析缓存与全文缓存后全量重建。WorkBuddy 按 `(mtime_ns, size)` 识别文件变化。Codex、Antigravity、DSH 按文件更新，ZCode 与 OpenCode 按来源更新（含 SQLite WAL/SHM 签名）。全库签名不变时复用原索引对象及下游排行缓存。
4. **全文解析**　`Store.get(sid)` 按需调用 `build(path, full=True)`。活跃的纯 `.jsonl` 会话使用尾部增量解析检查点：仅在 `(dev, ino)`、前缀哈希和文件签名核对通过时 `seek` 解析新增字节，并按大小保留检查点；跨分片复用按字节间隔记录的前缀检查点。`_derive()` 生成字符前缀和 `pref`、各调用的块数 `ctxns`、可见起点 `vfs`、轮次映射 `by_turn` 与冷启动记录。

默认预热只保留统计摘要。已有索引摘要可供 `global_stats()` 直接使用，缺失时再读取预热缓存或按需计算。外部源可在独立进程中解析，结果写入缓存前再次核对索引和隐私规则。

桌面启动器通过 `server/__main__.py` 加载服务。进程池启动子进程时跳过 HTTP 路由、页面和服务缓存的初始化。Antigravity 按数据库和配套文件的大小安排作业，大库单独解析。预热期间连续使用 `handoff --here` 时，轻索引复用未变化的 WorkBuddy 文件摘要，仍重新核对目录、标题和工作区。开始构建全量索引时丢弃这些临时摘要。

`Store(0)` 的全文缓存容量按 `max(32, min(会话数 + 8, 内存预算 / 1.8 MB))` 估算。预算取可用内存扣除 512 MB 后的一半与物理内存 25% 的较小值，缩容保留 25% 滞回区间。Linux 在显式刷新、缩容或变更隐私规则后可调用 `malloc_trim(0)` 回收堆内存。[配置参数](../guide/config.md#索引缓存) · [并行预热实测](benchmarks.md#外部源并行预热)

### 上下文计算

跨会话的 `actions`、`commands`、`waste` 和 `compare` 先限定公开范围。可直接使用的会话详情和统计在主进程读取。其余会话达到 4 个且估计数据量达到 24 MiB（Windows 为 48 MiB）时，`server/scans.py` 按来源估算 worker 内存并按 LPT（大任务优先）派发，决定是否并行。每次最多使用 4 个临时子进程，最多排入两批任务，按原会话顺序汇总，分页不会改变命中总数。并行会提高短时内存峰值，可在启动服务时设 `TRACE_NO_PARALLEL=1`。

每次调用的可见范围为 `[vf, ctxN)`。压缩可能改变起点 `vf`，已归档的块仍可检索。缓存边界按来源提供的命中量和可见字符比例估算。[统计口径](../guide/features.md#压缩与可见范围)

| 函数 | 结果 | 计算方法 |
| --- | --- | --- |
| `call_state(d, seq, i)` | 单块命中、未命中或跨边界状态 | 比较前缀和与边界，O(1) |
| `call_outline(d, seq)` | 可见块数、字符数、命中比例与边界块 | 二分定位边界与命中/跨界/未命中切分点，O(log B) |
| `block_users(d, idx)` | 携带指定块的调用范围 | 分别在 `ctxns` 和 `vfs` 中求右侧插入点 |
| `block_use_counts(d)` | 每个块的累计携带次数 | 对调用的可见区间做差分，再求前缀和，复杂度为 O(块数 + 调用数) |
| `global_stats()` | 跨会话用量、工具归因、排行与冷启动 | 聚合各会话摘要 |

### 原文检索

后台预建行前缀时，每个文件开始前会短暂让出 CPU，优先处理刚到达的查询。持续访问时仍定期推进。显式 `--warm` 和查询所需的即时解析不等待这段空闲时间。

`/find`、`/api/find` 和按块搜索可以使用行级检索。`_line_scan()` 通过 `mmap` 和字节匹配定位候选行，再由 `gen_trace.line_prefix()` 提供行前累计块数。`build(rows=...)` 只解析候选行，块号与完整解析一致。前缀按文件签名更新，独立于全文 LRU。无法确定块号时回退到完整解析。

Codex 在选定的分片内检索。`tt search` 默认按最新顺序返回。普通 `.jsonl` 的文件签名与索引一致时，可以从块表取得总块数，倒读文件，收满本会话配额即停。只有轻索引或读取 `.jsonl.zst` 时则从头读，按日期和消息类型筛选后保留最后几条匹配。系统 libzstd 可用时压缩文件按行解压（`iter_lines_raw()` 供 JSONL 解析器免拼行尾换行）。`find_blocks_fast` 与 `search_blocks_early` 在普通 `.jsonl` 上先做 512 KB 块级字节预筛（含 `\u00`/`\u` 守卫与多段 `message` 复核），`candidate_blocks` 的工具名探测窗口扩至 4 KB 以适配 `encrypted_content` 前置的长记录；`reasoning` 中明确为空的 `summary:[]` 在 `json.loads` 前字节级快跳，非空 `summary` 也在解码前剔除 `encrypted_content` 密文（仅计条数与原始字节数），可见摘要在非 lean 解析时提取为调用 `out` 输出段（不进 `ctx`/索引）；`reasoning_summaries_may_match` 只用 C 层正则定位 `reasoning` 行并扫描 `summary` 数组切片（不扫密文），避免密文触发误报与全量重解。Codex 的 Bloom 与倒排 grams 记为 `scope="blocks"`，确保 `scope=all`/`outputs` 不会被块级索引否决；`trace_server._block_rows_ext` 对 Codex 复用 `codex._file_may_match` 保留 `_tt_img` 占位放行语义。`parse(lean=True)` 对标准 `input_text` 列表输出免拼 `json.dumps` 直接计算长度、估算 token 并补喂 Bloom。工具返回与 `message` 中的内嵌图片载荷（`image_url` 的 `data:image/...;base64,`、文本日志内嵌的长图片 base64 及 Anthropic `source.data`）在 `json.loads` 前由 `core.text.strip_image_payloads()` 做字节级剥离：图片键值对替换为只含格式、宽高与大小的 `_tt_img` 短元信息，`tool_result` 仍按 `json.dumps` 输出干净的 `input_text`/`input_image` 数组以保持脚本回执段边界，用户 `message` 的图片项由 `_text()` 输出 `[图片 ...]` 短占位。图片编码因此不进入 `ctx.t`、列式块表 `n`、Bloom 或倒排 grams，也不参与搜索匹配（`bloom_from_raw_bytes` 同样先剥离再提 gram）。含 `_tt_img` 的行在预筛与候选阶段保守放行，由剥离后文本上的精确核对保证零假阴性与零假阳性。文件变化、块号或工具配对无法核对时回退完整解析。`find` 要统计全部命中次数和位置，不能按页大小提前停止。需要原图时按块号定位主分片的原始行并按需提取，不改动索引与缓存，见[块内嵌图片](../api-detail/sessions.md#块内嵌图片)。

并行扫描与检索在 Linux 上优先通过 `gen_trace._mp_ctx()` 选用低开销进程上下文（单线程 `fork`，多线程预加载 `forkserver`，Windows / macOS 或设置 `TRACE_FORCE_SPAWN=1` 时回退 `spawn`）。无磁盘缓存的全量 Codex 扫描会先并行读取各分片首行 `session_meta.session_id`（`peek_sid()`）选出最大加权候选（`.zst` 计 3× 权重），直走单遍 `_scan_codex_deep_file()` 消除两波重复解析；若实际胜出分片不同，则自动回退到 `_ext_digest_worker()` 补算。

会话级 Bloom 过滤器按唯一 gram 数在 1 KiB / 4 KiB / 16 KiB 三档中自适应选档（保持零假阴性，饱和仍以 16 KiB 全 1 位图兜底），用于排除不可能命中的文件。常规预筛上限为 50,000 个不同片段、400,000 次片段生成。构建倒排索引时上限分别为 120,000 和 2,000,000。大文件在分批切词时，如果仅去重后的 ASCII 词就已超过生成上限，立即停止构造位图。该会话仍参与后续检索，避免遗漏结果。

**可选磁盘索引**　`core/index_cache.py` 通过 `--cache-db` 或 `TRACE_INDEX_CACHE` 启用独立 SQLite 缓存，默认关闭。现行格式 `SCHEMA_VER=14` 使用受限标签 JSON 和二进制行前缀（`TTB1`），限制解压体积；倒排 posting 按稀疏 `u32` 列表或小端位图自适应编码。[缓存与隐私](../guide/config.md)

自动更新模式下，Codex 轻索引先在内存中记录新解析的文件，全量阶段再按最新文件签名写入 `ext_codex_files`。会话摘要、明细行、Bloom 位图和按 `scope=blocks` 落盘的倒排 grams 单独存入 `ext_codex_digests` / `sid_grams` / `gram_postings`。重启时可复用未变分片，仅重新解析有变化的文件。隐私会话不写入这些表。

### 交接与等待

- **会话选择**　`tt handoff --here` 核对源文件后即可用轻索引匹配公开工作区，后台继续补齐全库统计。多个候选时只读取本页候选的操作线索。工具请求与轮询按原顺序配对，再从最近一次操作往前查找修改和验证记录。
- **操作证据**　`history.action_evidence` 从选定会话的快照提取工具请求和返回。`codex_runs.py`、`workbuddy_runs.py` 关联异步启动与后续轮询。交接单保留原文块号。`demo --handoff` 对虚构会话使用相同规则。
- **轮次状态**　`server/turn_status.py` 返回[单次快照](../api-detail/turns.md)。锁定 Codex 轮次后，每次轮询核对目录中的文件集合和目标会话自己的分片签名。其他会话追加内容时可跳过全库扫描。`core/waiting.py` 处理等待时限、退避与游标。`core/relay.py` 核对原线程的接力回执，消息投递由获授权的宿主负责。
- **可见范围**　`core/mcp.py` 将工具限定在启动时指定的会话。工具权限与字段范围见[只读 MCP](../guide/integrations.md#只读-mcp)。

## 页面渲染

服务端生成 HTML、CSS 和 SVG。调用清单只包含块号、类型、命中状态、标题、字数及命令摘要。打开块页后，服务按分片返回原文。长日志被多次携带时，列表重复引用块号，无需重复传输正文。

| 组件 | 实现 |
| --- | --- |
| 首页 | `v_index()` 排序后按 `PAGE_SESSIONS=32` 分页。`clamp_p` 和 `pager` 保留筛选参数。`index_overview` 根据来源范围选择平台或模型视图 |
| 工作区 | `_workspace_cell()` 用原生 `<details>` 显示父目录、工作区和会话数量。色带宽度按会话数分配，展开后最多显示 8 个父目录，每个最多 4 个子项 |
| 指标与图表 | `kpi_cols()` 和 `kpi_weights()` 按内容估算列宽。`_donut_svg()` 使用 CSS 锥形渐变和径向遮罩。`gradient_segments()` 用 5 个累计百分比绘制趋势柱 |
| 日期 | 月历固定显示 3 个自然月。全部来源按平台拆分输入，单一来源按模型拆分。筛选规则见[首页时间范围](data.md#首页时间范围) |
| 会话关系 | `subagent_relations()` 使用公开索引建立父子关系。`user_kind()` 和 `user_disp()` 提供轮次类型与摘要，原文保留供检索 |
| 检索与导航 | `search_box()` 提交检索模式，`v_search()` 按需转入 `v_find()`。`back_link()` 从面包屑推导上级链接。`cache_hit_span()` 二分定位命中区间，`hit_fold_html()` 生成折叠清单 |
| 页面样式 | `page(need=...)` 结合页面组件确定 CSS 模块。`prefers-color-scheme` 控制配色，`prefers-reduced-motion` 和打印模式关闭动画。静态模式使用内联样式 |

**静态资源**　默认按页面组合 `/static/base-*.css` 与模块样式。启用 gzip 时采用独立的 `-gz` ETag 和 `Vary: Accept-Encoding`。`TRACE_NO_PERF_OPT=1`、`TRACE_NO_GZIP=1` 和 `/perf` 可调整相应选项。

**流式响应**　首页等待索引时可先返回文档头与进度条。大文件详情页按 `<!--ttbody-->` 分隔页眉和正文，通过 HTTP/1.1 分块发送。加载提示延迟 140 ms 显示，`DETAIL_GATE` 限制并发解析。缓存命中和小文件可直接返回整页。[页面体积与渲染实测](benchmarks.md)

## 运行环境

- **版本与更新**　`_read_version()` 按 `TRACE_VERSION`、程序目录 `VERSION`、源码 `scripts/VERSION`、`dev` 的顺序确定版本。自动检查默认关闭。`POST /update-toggle` 切换当前进程设置，`POST /check` 触发检查，`POST /download` 下载并校验附件。[安装与升级](../INSTALL.md)
- **同机监视器**　`monitor_url()` 通过本机 `/api/ping` 探测 Web 服务，超时 150 ms，结果缓存 15 秒。仅在探测通过时显示链接。
- **跨平台路径**　`data_dir()` 优先使用 `WORKBUDDY_HOME`，其次为 `~/.workbuddy`，Windows 还会检查 `APPDATA` 和 `LOCALAPPDATA`。SQLite 以 `Path.as_uri()` 构造只读连接，`Path.rglob("*.jsonl")` 递归定位记录。
- **Windows**　启动器隐藏 `python.exe` 窗口并保留标准输出，`PYTHONUTF8=1` 处理控制台编码。PowerShell 5.1 脚本使用 UTF-8 BOM。`/api/health` 通过 `ctypes` 读取进程内存。
