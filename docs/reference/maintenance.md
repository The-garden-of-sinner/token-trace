# 维护

仓库内容、路由声明与自检。更多细节参阅 [RELEASE.md](../RELEASE.md)。

## 文档维护

- 标题使用任务、对象或指标名称。首段说明用途，实测章节注明测量对象、条件和判断标准。
- 示例保留命令和可核对的结果。不同版本、样本或统计范围的数字分别标明基线与单位。
- 修改已被引用的标题时，同步更新站内链接并保留旧锚点。
- 新增、删除或移动文档后，同步更新 `scripts/docs.list`。两个 deb 构建入口按此清单保留相对路径，未列出的本地导出文件不会进入安装包。运行 `python3 -B scripts/test_docs.py` 核对清单、相对链接与锚点。

## 仓库内容

| 文件 | 作用 |
| --- | --- |
| `trace_server.py` | 完整模式入口：配置、数据层（`Store`）、搜索与排行计算、可视化原语及 `main()`；晚绑定并重导出 `server/` 符号，隐私开关写入独立设置文件 |
| `server/` | `__main__.py`（桌面服务入口）、`theme.py`（样式与 CSS 压缩）、`views.py`（HTML 视图）、`retrieval.py`（消息检索）、`history.py`（摘录与时间线）、`handoff.py`（候选、交接与断言审计）、`turn_status.py`（单次轮次状态快照）、`codex_parts.py`（Codex 多分片线程核验）、`codex_runs.py`（Codex 异步执行证据）、`workbuddy_runs.py`（WorkBuddy 包装与后台轮询）、`actions.py`（操作、携带量和子代理核算）、`comparison.py`（两期用量对照）、`scans.py`（并行分析与进度）、`images.py`（Codex 块内图片按需读取）、`analytics.py`（JSON API 与统计导出）、`routing.py`（路由与 HTTP 响应） |
| `core/` | `cli.py`、`demo.py`（内存回放虚构会话）、`demo_page.py`（交接练习 HTML 渲染）、`handoff_text.py` / `handoff_en.py`（中英文交接文本）、`cost_text.py`（开销与对照文案）、`share.py`（仅数字的 SVG 分享图）、`waiting.py`（轮次等待与游标）、`relay.py`（跨 Agent 接力验收）、`mcp.py`（单会话只读 MCP stdio）、`windows_app.py`（单文件部署与版本切换）、`events.py`、`text.py`、`privacy.py`、`desktop.py`（Linux 启停探活与源码指纹）、`memory.py`、`bloom.py`、`index_cache.py` |
| `sources/` | 六大只读数据源适配器（`codex` / `zcode` / `dsh` / `antigravity` / `opencode` / `_zstd`）与统一桥接层 `bridge.py` |
| `gen_trace.py` | 解析原语 + 静态模式生成器；`build(path, full=True)` 供服务复用 |
| `pricing.py` | 公开刊例价估算表，用于跨平台成本排序与横向对比 |
| `start.sh` / `install-desktop.sh` / `token-trace.desktop` | Linux 一键启动（纯 Python 探活与关停，不依赖 `curl`，支持 `TRACE_PYTHON`）、启动器安装与模板 |
| `windows/` | 源码启动器 `start.cmd` / `start.ps1`、查询入口 `bin/tt.cmd`、快捷方式和 PATH 注册脚本 `install-shortcut.ps1`、可选签名入口 `sign-release.ps1` |
| `scripts/` | 发行构建（`build_win_bat.py`、`build_deb.sh`、`build_deb.py`、`build_wheel.py`、`release.sh`、`VERSION`）、回归自检（`selftest.py`、`test_*.py`）、独立压缩校验（`verify_compact.py`）、演示与文档图生成（`make_demo.py`、`render_readme.py`、`make_icon.py`）、校验清单（`make_checksums.py`）、加载耗时探针（`probe_load.py`）、分源解析耗时探针（`probe_sources.py`） |
| `assets/` | `TokenTrace.ico`（内嵌进单 bat、供快捷方式用）与 `token-trace.png`（Linux hicolor 图标） |
| `skills/` | `skills/token-trace/SKILL.md` 是独立分发的通用查询与协作指引。平台差异和完整接口表留在手册。 |
| `docs/` | [文档目录](../README.md)、安装、使用、[API 总表](../API.md)与发行记录 |
| `docs/guide/` | 配置、界面、Agent 接入与接力验收 |
| `docs/api-detail/` | 会话、轮次、用量分析的参数与字段 |
| `docs/reference/` | 架构、统计口径、实测、限制与维护说明 |
| `docs/figure/` | 架构图与图源、界面截图、执行记录与分享图 |
| `docs/demo/` | 虚构样本的中英文单文件 HTML |
| `docs/archive/` | [工程归档](../archive/README.md)，保留历史实验条件、验证结论与原始提交 |
| `.gitignore` | 排除含会话原文的静态页与运行时产物 |
| `trace/` | 静态模式产物（不入库），随时可由 `gen_trace.py` 重建 |

**刻意不入库**：`trace/*.html`（约 45 MB，内嵌会话原文、工作区绝对路径与工具输出全文，
隐私密度最高）、`__pycache__/`、`*.pyc` / `*.log` / `*.bak*`、临时单页输出，
以及 `patch_cli.sh`（本机系统补丁，与工具无关）。代码里的本机绝对路径都已去掉，
文档只保留聚合统计，不含会话 id。

仓库地址：<https://github.com/The-garden-of-sinner/token-trace>（分支 `main`）。

### 更新免安装练习

更新界面截图时，先用 `scripts/make_demo.py` 在临时目录生成五源数据。按脚本说明将五个数据目录都指向样本，同时隔离 HOME、隐私规则与索引缓存。确认索引中只有虚构订单服务后再截图。交接页使用该项目的 WorkBuddy 主会话和 `?view=handoff`。不要截取日常使用的实例。

README 使用的中英文 SVG 放在 `docs/figure/`。

- **首页总览**　`overview.svg` 和 `overview.en.svg` 是独立的静态图。更新版本号、命令或交接单字段时，同步核对两版文字和示例块号。
- **工具执行记录**　运行 `python3 -B scripts/render_readme.py` 生成 `demo-trace.svg` 和 `demo-trace.en.svg`。工具请求、返回、编辑差异和引用编号须与固定虚构样本一致。

`docs/demo/demo-handoff.html` 和 `docs/demo/demo-handoff.en.html` 必须来自固定的内存样本。改动交接判定、词表或模板后，在临时目录用 `tt demo --html FILE` 和 `tt demo --lang en --html FILE` 生成两份新文件。比较差异再更新文档目录。`scripts/test_agent.py` 会检查文件内容与运行时一致。不要用真实页面导出来替换练习。

## 路由声明与自检

`server/routing.py` 定义并由 `trace_server.py` 重导出的 `ROUTE_SPEC` 是 **56 条**（21 HTML + 35 JSON）路由 / 端点的单一事实源。
每条声明带 `pattern`（HTML 正则）、`view`（处理函数）、`route`（文档路径）、
`doc`（说明）与 `sample`（自检样例）；`HTML_ROUTES` 分发表和 `/api` 文档页的两张表
都从它生成。新增 JSON 端点需要同步 `server/analytics.py` 的分发和路由声明，新增模块还需纳入 Windows 打包清单。

```bash
python3 -B scripts/test_docs.py                   # 文档清单、相对链接、锚点与核心口径同步校验
python3 -B scripts/test_windows.py                # Windows 部署、迁移和运行实例复用
python3 -B scripts/test_agent.py                  # 五源操作、文件筛选、命令状态、刷新、隐私、图片和 CLI 回归
python3 -B scripts/test_agy_results.py            # Antigravity 工具结果配对、压缩边界推断与 JSON 参数还原
python3 -B scripts/test_bloom_adaptive.py         # 自适应 1/4/16 KiB Bloom 选档与零假阴性回归
python3 -B scripts/test_handoff.py                # server/handoff.py 的证据、审计、候选、分页、排除与隐私回归
python3 -B scripts/test_workbuddy_runs.py         # WorkBuddy 用户包装、编辑回执、后台轮询和 Git 收尾
python3 -B scripts/test_waste.py                  # 去重、重复行、注入证据和网页隐私
python3 -B scripts/test_compare.py                # 事件日、相邻等长区间、失败后重试和基期缺失
python3 -B scripts/test_scans_lpt.py              # 并行扫描的来源内存估算与 LPT 调度
python3 -B scripts/test_tail_resume.py            # 活跃 JSONL 尾部增量解析检查点与回退校验
python3 -B scripts/test_wheel.py                  # 离线构建白名单、内容校验、安装后的命令与服务
python3 -B scripts/test_mcp.py                    # stdio 握手、消息边界、绑定会话与隐私切换
python3 -B scripts/test_codex_turns.py            # Codex 事件、消息阶段与索引兼容
python3 -B scripts/test_codex_opt.py              # Codex 密文快跳、可见摘要输出段与块级预筛回归
python3 -B scripts/test_codex_cache.py            # Codex 两阶段建库、跨进程复用、增量刷新与隐私
python3 -B scripts/test_codex_performance.py      # 无磁盘缓存的检索、交接、交错等待与 zstd 回归
python3 -B scripts/test_dsh_turns.py              # DSH 终态、非 shell 错误识别、visible_range 与工具审批
python3 -B scripts/test_opencode.py               # OpenCode V2/V1 只读解析、压缩 visible_range、原生 idle 终态、凭据隔离与增量刷新
python3 -B scripts/test_turn_status.py            # 轮次关联、游标、权限和未变快照复用
python3 -B scripts/test_wait_sources.py           # 三种弱信号来源的候选与阻断条件
python3 -B scripts/test_waiting.py                # 假时钟、断线、截止时间与退出码
python3 -B scripts/test_wait_e2e.py               # 临时 HTTP 服务、独立 CLI 和动态追加的虚构事件
python3 -B scripts/test_wait_multipart.py         # Codex 跨文件、父子线程隔离、尾部未配对、重放、权限、CLI 和 MCP 续等
python3 -B scripts/test_relay.py                  # 只读接力验收、错误编号、并发插入和撤权，不投递消息
python3 -B scripts/test_date_ranges.py            # 双向选日、跨日会话、时间边界和工作区统计口径
python3 -B scripts/benchmark_handoff.py           # 三种 CLI 的固定任务对照，--json 展开逐例结果
python3 -B scripts/selftest.py                    # 全站检查
TRACE_TEST_PORT=8901 python3 -B scripts/selftest.py
```

先用 `tt demo --relay --json` 离线验证投递前插话、投递后先收到回执与先收到插话三条路径。手动核对真实接力时，按[接力指南](../guide/relay.md)运行 `tt relay`。`core/relay.py` 复用 `core/waiting.py` 的游标和等待逻辑，`scripts/check_relay.py` 兼容原有 JSON 入口。两者都不投递消息。

切换常驻进程前，核对当前启动环境与原服务能看到相同的数据源。受限的 Agent 可能可以调用 tt，却不能读取 WorkBuddy 项目目录。Linux 启动器检测到该目录存在但不可读时，会保留已有进程。应在原来有权读取数据的桌面环境运行启动器，切换后用 `tt sessions --here` 核对双方会话可见性。无须修改源目录权限。

`test_windows.py` 在临时目录验证安装和升级。Linux 下用打包后的 Python 入口检查旧版迁移、文件是否重写和查询前后的进程 ID。Windows 下另测桌面与开始菜单快捷方式、PATH 去重和 `tt --help`，测试用临时目录代替实际桌面和用户 PATH。

`selftest.py` 起临时服务（默认 8899）后依次核对以下项目。声明无重复且与分发逐条一致、
全部 view 可调用、21 个 HTML 路由的状态码 / 单页 ≤ 200 KB / 严格零脚本
（`<script>`、内联事件、`javascript:`、外链资源与 `<link>` 全为 0）/ 页脚体积与
实际响应一致、35 个 JSON 端点的 `{ok:true}` 信封、`/api` 文档覆盖全部声明、
**压缩感知专项**（方向一致、旧块仍可打开、区间外返回 `None`、
真实 `pin` 不受影响、未压缩会话 `vf` 全 0）、7 个分页路由 `p=999` 不出现空表、
首页放大索引 33 / 132 / 400 会话均 ≤ 200 KB、空库首页样式完整、
缓存容量自适应、命中块折叠后块行不丢、
只读查询不写盘与 `write_files=false`。结束自动 `POST /shutdown` 退出，
有失败返回 1。分页统一走 `clamp_p()`，与 `pager()` 同步夹取页码。

v2.3.2 在 Linux 隔离演示库上通过 **678 项自检**，本轮新增块内嵌图片接口后为 **680 项**。21 条 HTML 路由全部返回 200，页面不含脚本，单页均 ≤ 200 KB。`core/demo_page.py` 供 `/demo` 和 `tt demo --html` 共用，测试逐字节比较同一语言的网页和离线输出。
Windows 上实跑 **595 项**（跳过 18 项 POSIX/Linux 专属用例：`start.sh` 启停探活、
Linux 桌面启动器与 `--listen-fd` 接管），本机剩 3 项平台环境相关失败
（`start.sh status` 的 `python3` 解析、Linux `malloc_trim`）。
依赖实时会话库的断言（`/stats` 会话数、逐块/逐调用行数、`from/to` 聚合、`cx=1`）
在会话文件持续写入时会偶发漂移；把 `WORKBUDDY_HOME`、`CODEX_HOME`、`ZCODE_HOME`、
`DSH_HOME`、`AG_HOME`、`OPENCODE_HOME` 指向空目录可触发脚本内的隔离演示语料（冻结数据）复跑排除漂移。
「真实累计输入 token」检查在主进程中独立累加 `rawUsage` 原值，再与 `build()` 结果比对。使用同一份样本可避免并发写入导致的误报，并验证上下文压缩修正未改变原始用量。
