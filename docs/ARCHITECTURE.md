# 架构与实现

以回查一条测试命令为例，`tt` 先从会话索引定位项目，再按块号取得工具请求和返回。命令行可以请求结构化字段，浏览器只加载当前页。两者使用相同的记录编号。

## 架构一览

![Token 轨迹 · 架构图](architecture.svg)

| 层 | 职责 | 刻意不做 |
| --- | --- | --- |
| 数据源 | `sources/` 下每平台一个模块：WorkBuddy（`projects/**/*.jsonl` + `workbuddy.db`）、Codex（`~/.codex/sessions/**/rollout-*.jsonl[.zst]`）、ZCode（`~/.zcode/cli/db/db.sqlite` + model-io 补充源）、DeepSeek Harness（`~/.dsh/sessions/**/session.v4.jsonl.zstd` 事件流）、Antigravity（`~/.gemini/antigravity/conversations/*.db` 的 protobuf 遥测），全部只读；`bridge.py` 把五个源归一成同一套 `ctx[]` / `calls[]` | 不写回、不复制一份数据、不建中间库 |
| 数据层 | `build(path, full=True)` 重建块序列；`Store` 按会话数自适应常驻 + 前缀和派生索引 | 默认不建倒排索引、不落盘；可选 `--cache-db` 仅写独立缓存文件 |
| 计算层 | `call_state` / `call_outline` / `block_users` / `search` / `trend_rows` 等，O(1) 或二分 | 不把整段上下文展开到页面 |
| 渲染 / API 层 | 每请求只产出一屏 HTML 或一条 `{ok, data, meta}` JSON；CSS 按页注入 | 不一次性注入大 JSON、不截断全文 |

外部源统一走 `sources/bridge.py`：会话 id 带平台前缀（`codex-` / `zcode-` / `dsh-` / `antigravity-`），伪路径 `<src>://<sid>` 在 `build()` 入口分发，下游的统计、检索、路由不需要知道原始数据是 JSONL、SQLite、zstd 事件流还是 protobuf。

## 实现要点

**交接查询**从 `core/cli.py` 发起。`server/handoff.py` 通过 `retrieval.selected` 在公开会话中匹配工作区，多个候选只返回选择线索。选定 SID 后，`history.action_evidence` 读取单会话快照，`codex_runs.py` 关联异步启动和轮询。交接单保留原始块号，按需通过块接口回查，不执行历史命令。离线 `demo --handoff` 对内存中的虚构会话调用同一套判断规则。

入口、数据层与计算层在 `trace_server.py`，样式 / HTML 视图 / JSON 分析接口 / HTTP 路由拆分在 `server/`
（`theme` / `views` / `analytics` / `routing`，通过 `bind()` 晚绑定宿主模块并由 `trace_server` 原名重导出，保持外部入口与单测兼容），
解析原语在 `gen_trace.py`（`build`、`scan_all`、`brief`、`cmd_html`、`seg_user`），通用能力在 `core/`
（`text` / `privacy` / `desktop` / `memory` / `bloom` / `index_cache`），五个平台在 `sources/`；两个模式共用同一套口径。

架构图的源文件是 `docs/architecture.mmd`，改完导出 `docs/architecture.svg`（README 引用的是 SVG）。

**索引和全文缓存。** `Store.sessions()` 常驻会话索引（60 秒或
`/?refresh=1` 失效），从 `workbuddy.db` 补 `cwd` / 标题，从 jsonl 补统计与按模型拆分的输入
token（按 `providerData.model` 分组，展示名取全库得票最多的写法）。索引按**文件 / 源**做增量缓存：本地 WorkBuddy 每个 jsonl 以 `(mtime_ns, size)` 为签名，外部源（Codex / Antigravity / DSH 逐文件、ZCode 逐源、并附外部会话级 digest 缓存）同样只重扫变动的那一两个文件与对应会话，未变历史直接复用，活跃会话持续追加写入在 60 秒 TTL 到期后也不再触发整库重扫；
全库签名未变时返回同一个索引列表对象，`rank_rows` / `rank_sorted` 等下游缓存继续命中。
实测 35 个会话全量 2.5 s，数据未变时刷新 7.7 ms、单文件变更 15 ms。db 不可读时只影响标题 / 工作区的兜底，
模型环与所有 token 统计照常可用。
`Store.get(sid)` 第一次访问某会话时调 `build(path, full=True)`，最大会话解析 0.69 s；
`_derive()` 一次算好 `pref[]` 累积字数前缀和、`ctxns[]` 每次调用前的块数、
`by_turn` 归属、冷启动断点与全量 KPI。默认**不建倒排索引、不落盘、不改源文件**；
可选 `--cache-db` 只写独立 SQLite 缓存文件，仍不改源文件。
服务启动后另起后台线程预热会话（`warm_pick` + `do_warm`：本地主进程串行、外部源交 3 个 spawn worker，派生与摘要压缩都在 worker 里做，两边重叠）。**预热默认只产摘要**：`Store._digest()` 把派生结果压成约 1 KB 的 `/stats` 摘要，ctx / calls 当场丢弃，于是 `/stats` 不必把全库全文塞进 LRU（常驻 77 MB，旧行为 392 MB），详情页则按需解析并用 chunked 骨架兜住等待。`TRACE_WARM_FULL=1` 回退旧行为；`TRACE_WARM_LOCAL=1` 只预热主源；`TRACE_NO_WARM_BG=1` 完全关掉预热。

**冷启动分两段**：请求驱动的首次访问先跑 `gen_trace.scan_light()` 建「轻索引」——只对首页需要的行类型（`function_call` / `message` / `ai-title` / `session-meta` / `credit-usage`）做 `json.loads`，跳过 `function_call_result`（55.6% 字节）/ `reasoning` / `file-history-snapshot`；首页立即用这份索引渲染。随后后台线程等首屏 HTML 发出（`FIRST_HOME`）再跑全量 `scan_all(force=True)`，补齐 `digest` / `rows_b` / `rows_c` 并 swap，`/stats`、`/rank`、`/tools` 等在 `_deep_ev` 上等全量。逐行累加只有一份实现（`_scan_acc`），所以两段口径不可能漂：357 个会话逐字段 0 差异，首页 HTML 逐字节相同。`TRACE_NO_LIGHT_INDEX=1` 关掉这条快路径。

**计算层。**

| 函数 | 做的事 | 复杂度 |
| --- | --- | --- |
| `call_state(d, seq, i)` | 第 seq 次调用里第 i 块是命中 / 未命中 / 跨边界 | **O(1)**，用前缀和比边界，不展开上下文 |
| `call_outline(d, seq)` | 本次带上几块 / 多少字 / 命中比例 / 边界落在第几块 | 边界用 `bisect` 定位 |
| `block_users(d, idx)` | 哪些调用带上了这个块 | `bisect_right(ctxns, idx)` |
| `block_use_counts(d)` | 一次算出**每个块**被多少调用携带（区间差分 + 前缀和） | **O(B + C)**，替代逐块两次二分 `O(B log C)`；本机 3906 块实测 3.6 ms vs 43 ms |
| `global_stats()` | 跨会话聚合、最贵调用、最贵块 / 最大块、冷启动断点、单价 | 内存遍历一次 |
| `search()` | 940 万字原文里找关键词，返回片段与跳转链接 | `re.compile(escape(q), I)` 直接扫原文，不复制小写副本 |

**前端：列表页只放引用。** 浏览器只做三件事：显示 HTML、点链接、原生
`<details>` 折叠。没有虚拟滚动库、没有一次性注入的大 JSON、没有前端模板。
**正文不进列表页**：调用详情页只列块的「序号 / 状态 / 类型 / 标题 /
字数 / 命令摘要」，点进去才由 `/b/<idx>` 单独返回一片正文。同一个 58 万字的大块
无论被 800 次调用带上，列表页都只出现一行引用，全文放在自己那一页分 49 片。

**前端视觉：服务端算好的 CSS / SVG。** 图形全是服务端算好的 CSS / SVG 属性字符串，
没有图表库、没有 canvas、没有 `<script>`，也不新增一次全库遍历：

| 手法 | 落点 | 开销 |
| --- | --- | --- |
| 设计令牌 + 深浅色 | `CSS` 的 `:root` 与末尾 `prefers-color-scheme` media；主色 `--accent` 为低饱和墨青，文字链接用 `--link` / `--link-h` 并有全局 `a` 兜底；分类色 `--p0..--p4` 同时供行内 style、SVG 与渐变 | 基础 CSS 每页固定 +1.4 KB；行内颜色不再写死，深浅色各切一次 |
| 连续数字带与概览面板 | `kpi()` 先用 `kpi_cols()` 按项数选列（6/7/4…），再用 `kpi_weights()` 按每格「文字宽度估算」输出 `--kcols` 的 `fr` 表：CJK 记 1em、西文 0.56em，同一列的多个单元格取最宽值，加固定底盘并按 2.6 倍封顶。grid + 1px 间隙露出底色当分隔线，数值 `white-space:nowrap`；首页 `CSS_INDEX` 的 `.hero` 再把 KPI 与三张图合成一块面板、细竖线分栏 | 列数固定后每行填满，列宽随内容伸缩（28 项实测 1 : 1.9），窄屏 3 列 / 2 列自动降级；纯服务端算宽度，无脚本 |
| 工作区递归卡片 | 第三列的「父目录 → 工作区」树收进原生 `<details class="wsfold">`，收起时是**三行树状摘要**（`N 个 parent 目录` / `├─ M 个工作区` / `│ └─ K 个会话`，逐层右移、连接符等宽对齐）+ 分隔线下的**按 parent 目录 · 会话分布色带**（每段一个 parent，段宽 = 该目录会话数，色深按排名连续递减，与月历共用单色连续明度语言；`[data-tip]` 给目录名与绝对数），展开才铺开完整树（父目录最多 8 个、每个最多 4 个子项，其余折叠计数） | 零 JS；三块分别是「按平台环 / 按时间月历 / 按目录色带」三种切分，右列不再靠截断目录名的残缺文字凑高度；三列主内容由 `.ovbody` 吃掉剩余高度垂直居中，图例行数 / 平台数变了也能自适应 |
| 构成环 | `compose_bar()` 与首页平台/模型环共用 `_donut_svg()`：纯 CSS `conic-gradient` + 静态径向遮罩（零 SVG 大圆弧/虚线描边，彻底避免 Chromium/Skia 弦线粘连），配明细行与 ≈ 口径标注 | 无 SVG `<path>`/`<circle>` |
| 渐变色带柱 | `gradient_segments()` 只输出 5 个累计百分比 `--s0..--s4`，渐变本体写在 `.trend a i` 一条规则里 | 40 根柱从约 200 个 DOM 降到 40 个，趋势页反而更小 |
| 热力图 / 块地图 / 走势线 | `activity_heatmap()` 复用已缓存的会话索引；`block_treemap()` 只在 `/map` 页排序一次块列表；`visible_series()` 直接读 `_derive()` 的前缀和 | 不新增索引、不缓存大对象 |
| 按需 CSS | `page(need=...)` 显式声明 + body 里 `class="viz"` / `hm` / `map` / `chart` 探测，二者取并集；首页固定声明 `need=("index",)` | 检索 / 全文页不带图表 CSS；空库首页也不会丢 `.hero` / `.toolbar` |
| 首页分页 | `v_index()` 先排序再按 `PAGE_SESSIONS=32` 切片，`clamp_p` + `pager` 保留 `sort` / `ws` 参数 | 单页体积与会话总数无关（400 会话仍 46.8 KB） |
| 缓存容量 | `Store(0)` 自适应 `cap = max(32, min(会话数 + 8, 内存预算 / 1.8 MB))`，预算 = min(可用内存 − 512 MB 后的一半, 物理内存 25%)，收缩留 25% 滞回 | 避免 cap < 会话数 导致的全库重解析，同时不让低内存机器被缓存压垮 |
| 内存归还与预热 | 清空会话缓存（显式刷新 / 缩容淘汰 / 隐私变更）后 `trim_heap()` 调 glibc `malloc_trim(0)`（仅 Linux；其它平台首行平台判断直接返回 False，不加载任何东西）；预热默认覆盖全部会话：本地在主进程串行、外部源交 3 个 spawn worker，`_derive()` 也在 worker 里做，两边重叠 | 刷新后 RSS 316 → 124 MB（trim 30~33 ms）；外部源边际从 +6.95 s 降到 +1.22 s（5.7×），总预热 29.9 → 23.8 s，同时 /stats 保持 0.6 s |
| 行级检索 | `/find`、`/api/find`、`search?scope=blocks` 不再整份解码：`_line_scan()` 用 `mmap + bytes.find` 定位含关键词的行（有 ASCII 字母时分块 `lower`，绝不用 62 MB/s 的 `re.I`），`gen_trace.line_prefix()` 给出「行 → 块号」前缀和，`build(rows=...)` 只解这几行 | 结果与整份解析逐字段一致（`idx` / `href` / 分片 / 命中数 / 片段），`Stdout` 20.3 s → 4.1 s、`计划` 13.8 s → 1.5 s，峰值 RSS 348 → 105 MB；前缀只占 1.2 MB 且按 `(mtime_ns, size)` 增量维护 |
| 过渡 | `@view-transition{navigation:auto}` 跨文档视图过渡（`:root` 不做快照，`.plat-mark` / `.ovgrid` / `.kpi` 与按指标+值匹配的 `.kpi-value` 共享过渡；旧读数 140 ms 快退、新读数延迟 80 ms 接力滑入防残影，旧画像 160 ms 退出；`:root:active-view-transition` 期间停掉 `.hero` 过渡与 `.ovgrid .donut-arcs` 扫圈，避免双动画冲突）、首开时 `.hero` 与首屏前 6 条 `.session-row` 用 `@starting-style` 轻量落位，且每条 `.session-row` 与 `.subtree` 均启用 `content-visibility:auto`（离屏行及其 SVG 图标与隐私表单在切页首帧直接跳过布局绘制）；冷启动 / 刷新 `#ttboot.now` 结束后，`BOOT_OFF` 衔接页眉/正文上浮、KPI 错峰抬入、3 块月历错峰显现与环图顺时针扫圈；构成环用纯 CSS `conic-gradient` + 静态径向遮罩配合 `@property --tt-sweep`（`contain:strict` 隔离在 84/112 px 盒内，避免 SVG `<path A>` / `stroke-dasharray` 触发 Chromium/Skia 弦线三角粘连），折线用 `clip-path` 从左往右揭开，刷新图标改纯三次贝塞尔 `<path>`，渐变色带柱 `scaleY` 拉起；交互过渡用 `--ease: cubic-bezier(.22,.68,.24,1)`，入场用 `--ease-in: cubic-bezier(.4,0,.2,1)`；首页在已有内存索引时超过 60 s TTL 走 stale-while-revalidate 毫秒直出并后台增量刷新，子代理关系按索引对象缓存，不再在切平台时弹整屏骨架或重复全量计算 | 纯 CSS，服务端零开销；`prefers-reduced-motion` 与打印一并关闭；切平台零偶发重载、无粘连线、无 KPI 残影 |
| 返回上一层 | `back_link()` 从面包屑倒数第二项**往前找第一个带链接的层级**（不带 `ref` 的块全文页中间一级无链接，会回退到会话概览），输出固定胶囊 + 页脚文字链接 | 一处推导覆盖全部视图，每页多一个 `<a>` |
| 命中块折叠 | `cache_hit_span()` 用前缀和 + `bisect` 求命中前缀 `[lo, hi]`，`hit_fold_html()` 输出原生 `<details>`；折叠态为紧凑胶囊、展开态铺全宽，箭头旋转 + 高度渐变 | O(log B) / 次，不逐块遍历 |
| 轮来源标签 | `gen_trace.user_kind()` 按 `isCompacted` / `isSummary` / `<cb_summary`、`<task-notification` / `<task-id>`、`isMeta`、`startsNewUserRequest` / `<user_query` 依次判定；`user_disp()` 给非真人输入一句可读摘要，`q` 原文保留供全文检索；`turn_chip()` 输出标签，`v_session` 按 `?kind=` 筛选 | 复用解析时已在手的字段，零额外遍历、零新增索引 |
| 静态模式同步 | `gen_trace.render()` 的每轮概要同样显示类别标签与可读摘要 | 离线兜底口径一致 |
| 子代理标注 | `scan_all()` 在同一次逐行遍历里记 `isSubAgent` / `agent` / `rootRequestId` / 首条时间戳 / `Agent` 调用的时间与 `conversationRequestId`（`agent_reqs`）；`subagent_relations()` 先用 `rootRequestId` 精确匹配，匹配不到再退回 5 秒时间窗；结果按全量公开索引对象缓存一次，切 `src`/`ws`/`sort`/`order` 直接复用，会话列表按结果打「子代理」/「N 个子代理」标签 | 零额外全库遍历；精确匹配 O(子代理数)，只有未命中的才走时间窗；无子代理时无标签，页面不多一块高度 |
| 首页全库画像 | `index_overview(ss, focus)` 按视图分发：`focus` 为空（全部）走 `_platform_charts()` 输出平台拼接环 + 月历热力图，非空走 `_model_charts()` 输出模型环 + 同款月历（平台色）；`_workspace_cell()` / `_donut_cell()` / `_overview_shell()` 复用外壳。只聚合 `STORE.sessions()` 的 `src / models / model / days / day_models / mtime / ws / pin`。平台环对 <1.2% 的段做弧宽保底后等比归一，图例仍给真实占比；模型环按占比 ≥1% 筛选主模型、其余并入「其他 N 个模型」。热力图走 `_by_day()` / `_by_day_model()` → `_cal_window_fixed()`（恒定 `CAL_MONTHS=3` 个自然月、定宽 14 px 方格不缩放；仅当筛选范围与默认近 3 个月无交集时平移窗口）→ `_cal_block()`：每月 7 列 × 6 行方格、`opacity=0.10+0.90*√(v/窗口峰值)` 做**连续**色阶，补位与未来日期只占位不显示、无记录留 `--track` 实底、时间筛选范围外日期画单层 `repeating-linear-gradient` 棋盘马赛克；全部视图 `[data-tip]` 气泡按平台拆分输入 token，单平台视图按模型拆分输入 token | 零额外全库遍历、零新增索引、不依赖 `workbuddy.db`；旧索引无 `days` / `day_models` 时回退 `mtime` / `models` 兜底；悬停零 JS |
| 同机互链 | `monitor_url()` 用 `http.client` 直连 loopback 的 `/api/ping`（不走 `http_proxy`、150 ms 超时），成功与失败都按 `MONITOR_TTL` 缓存；`monitor_link()` 只在探测通过时输出 `<a target="_blank" rel="noopener">` | 每 15 s 最多一次本地连接；不通时输出 0 字节，页面不留死链 |
| 版本与更新提示 | `_read_version()` 依次取 `TRACE_VERSION`（单文件 bat 注入）→ 程序目录 `VERSION`（deb 装到 `/usr/share/token-trace/VERSION`）→ `scripts/VERSION`（源码运行）→ `dev`；`UPDATE["auto"]` 默认 `False`，`check_update()` 只在开关打开后由 daemon 线程查一次 GitHub `releases/latest`（5 s 超时），结果只写模块级 `UPDATE` 字典；`update_newer()` 按数字元组比较，`update_banner()` 只读缓存渲染；页眉顶行 `update_tools()` 画开关 + 当前版本 + 检查更新按钮 + 结果浮窗，开关关闭态经 `#upd-confirm` 的 `:target` 弹确认层（`.upd-scrim` 独立遮罩层可点空白关闭，`blur(4px)` 轻模糊 + `.upd-card` 圆角卡片一次 `updRise` 上浮，标题/说明/按钮三级分层；`prefers-reduced-motion` 下停动画）；`POST /update-toggle`（`on=0\|1`）切 `UPDATE["auto"]`（关闭时清结果、开启时后台查一次）后 303 跳回同源 Referer，`POST /check` 查完同样 303 回来源页带 `#upd-result`（`/perf-toggle`、`/update-toggle`、`/check`、`/download` 均已改为 `POST` 表单，拒绝 `GET`/`HEAD` 返回 405），由 `#upd-result` 浮窗渲染已是最新 / 有可用更新 / 失败 / 禁用四种结果，不再出独立结果页；胶囊内只分两区一线（一道 `.upd-sep` 分开自动开关与版本区），外壳上下 padding 3px / 圆角 9px + 莫兰迪灰绿底（`--upd-bg` / `--upd-bd`，明暗双主题，与纯白主背景拉开），压窄整条高度，版本区是灰底细边框药丸 `.upd-ver`（`--track` 灰底 + `--upd-bd` 细边框、hover 填实色）+ `.upd-cur`「当前版本 `<code>vX</code>`」说明（版本号同走灰底 + 细边框的 markdown 行内代码风格：等宽字 + `--track` 底 + `--upd-bd` 描边 + 2px 小圆角 + 紧凑 padding，复用全局 `code` 样式并局部覆盖）；页脚去掉重复目录导航，`version_link()` 输出 `.foot-brand` 品牌签名（项目名等宽加粗 + 版本徽章，左边框与说明文字隔离）+ © 署名双链接（`ZHIHU_URL` / `GITHUB_URL`） | 零 JS、零新增依赖；页面永不等待网络；新安装默认不联网，`--no-update-check` / `TRACE_NO_UPDATE_CHECK=1` 强制禁用且开关置灰；任何失败静默 |
| 统一检索 | `search_box()` 用 `radio + label` 分段开关（无 `id`、无脚本、同页可复用），固定 form action，`v_search()` 按 `mode` 分流到 `v_find()` | 零 JS、零新增路由；分页仍直连 `/find` |
| 按需 CSS（续） | `CSS_FOLD` / `CSS_NAV` / `CSS_INDEX` 分别按 `hitfold` / `navgrid` / `ovgrid` 注入 | 只有用到的页面才带对应图表样式 |
| 降级 | 渐变色标不被老浏览器识别时回落纯色轨道（柱高与链接不变）；`prefers-reduced-motion` 关动效；数据不足显示统一空态 | 信息不丢，静态预览仍可读 |
| 静态资源与流式骨架 | `PERF_OPT`（默认开，`TRACE_NO_PERF_OPT=1` 或 `/perf` 关闭）把 CSS 拆成同源强缓存 `/static/base-*.css` 与 `mod-*.css`；`GZIP_STATIC`（默认开，`TRACE_NO_GZIP=1` 或 `/perf` 关闭）按需懒预压缩 gzip（`level=6, mtime=0`）并配独立 `-gz` ETag 与 `Vary: Accept-Encoding`；流式页面先 flush 60 fps CSS 骨架再补正文 | CSS 全模块 77.2 KB → 19.6 KB（4.3×，内存仅多占约 20 KB）；详情页 46 MB 会话首字节降至毫秒级 |
| 检索预筛与可选磁盘缓存 | 会话级 4 KB Bloom 预筛（常规 `50,000` 唯一 gram / `400,000` 发射量双闸门，倒排 `keep_grams=True` 独立上限 `120,000` / `2,000,000`，超限跳过入倒排回退流式扫描，零假阴性）+ 行级分块早停；`/find` 未缓存文件合并为单次 `open/mmap`；`core/index_cache.py` 提供可选 `--cache-db`（`TRACE_INDEX_CACHE`）SQLite 持久化缓存（`SCHEMA_VER=5`，本地和外部摘要均包含工具携带量和按 usage 统计的块开销，采用受限标签 JSON + 裸二进制行前缀与 128 MB 有界解压；隐私会话落盘前脱敏为 `_priv_stub` 统计存根，保留 token/积分/金额汇总并剥离标题、工具/命令明细、行前缀与倒排表）；默认关闭零写盘，`/perf` 页管理零写盘开关与可选落盘设置；仅开启磁盘缓存或修改非默认 gzip 偏好时原子写入用户配置目录 `perf-cache.json`，全恢复默认即删 | 冷启搜索 `trace` 0.57 s / `性能` 0.93 s / `token` 0.39 s；`/api/analytics/calls` 排序 `heapq` 快 5.8–12.9×、无排序 CSV/JSONL 导出真流式（TTFB 快 10–72×） |
| 详情页流式 | 详情页是唯一会现解析的页面：`page()` 在页眉与正文之间留 `<!--ttbody-->`，Handler 用 HTTP/1.1 chunked 先发 head + 页眉 + 骨架并 flush，解析完再补正文；骨架 `opacity:0` + `animation-delay:140ms`，60 ms 内的会话看不到它 | 46 MB 会话首字节 8.7 s → 2~25 ms；2 MB 以下与缓存命中仍走整页；解析加进程级串行闸门，避免多页并发各自慢 3.7 倍 |

静态模式（`gen_trace.py`）保留自己那套内联样式，继续作为浅色离线兜底，
与完整模式的视觉增强互不影响。

**跨平台要点。** 全部运行期 Python 模块只依赖标准库：

- 数据目录由 `data_dir()` 统一解析，优先级 `WORKBUDDY_HOME` > `~/.workbuddy` >
  （仅 Windows）`APPDATA` / `LOCALAPPDATA`；
- sqlite 只读连接用 `Path.as_uri()` 生成 `file:///C:/...?mode=ro`，
  避开 Windows 路径里的反斜杠与盘符；
- `/api/health` 的 `rss_mb` 在 Windows 上走 `ctypes` 调 `GetProcessMemoryInfo`，Linux 仍读 `/proc`；
- 会话扫描用 `Path.rglob("*.jsonl")`，不依赖路径分隔符，也能覆盖多层目录；
- 启动器用 `python.exe -WindowStyle Hidden`，不用 `pythonw.exe`
  （后者 `sys.stdout` 为 `None`，会让 `print()` 崩）；
- `PYTHONUTF8=1` 避免 Windows 控制台中文乱码，两个 `.ps1` 以 UTF-8 BOM 保存，
  供 PowerShell 5.1 正确读取。
