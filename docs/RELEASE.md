# 发行与版本

## 发行产物

Release 提供两个安装包（Linux deb 另有固定别名）和一份校验清单。安装方法见[快速开始](../README.md#快速开始)。

| 产物 | 平台 | 用法 |
| --- | --- | --- |
| `token-trace_<版本>_all.deb` | Debian / Ubuntu / 麒麟等 | `sudo dpkg -i ...`，应用菜单或终端 `token-trace` |
| `token-trace_all.deb` | 同上 | 不带版本号的固定别名，与当前版本 deb 字节相同，供 `releases/latest/download` 直链 |
| `TokenTrace.bat` | Windows | 双击安装或升级，新开终端用 `tt` 查询 |
| `SHA256SUMS` | 全平台 | `sha256sum -c --ignore-missing SHA256SUMS` 核对已下载附件的完整性 |

### Linux：deb 包

```bash
sudo dpkg -i token-trace_<版本>_all.deb
token-trace                  # 起服务 + 开浏览器
token-trace stop             # 停止
token-trace status           # 查看状态
TRACE_PORT=9000 token-trace  # 换端口
```

装到 `/usr/share/token-trace/`（3 个顶层 `.py`、`core/`、`server/`、`sources/`、`scripts/` 下的演示生成器、`docs/`、`skills/`、双语 README 和 LICENSE）、`/usr/bin/token-trace`、`/usr/bin/tt`
和 `/usr/share/applications/token-trace.desktop`。依赖只有 `python3 (>= 3.8)` ——
探活与关停都走 Python 标准库，不依赖 `curl`；没有 `xdg-open` 时只打印 URL，不会失败。
只读[本机各平台的会话记录](reference/data.md#默认读取位置)。两个 deb 入口按 `scripts/docs.list` 保留离线文档目录结构。

### Windows：单文件 bat

`TokenTrace.bat` 是自包含的单文件，内嵌 Python 运行模块、演示生成器、版本号、图标、快捷方式脚本和 Agent 技能。BAT 使用 ASCII 和 CRLF，不带 BOM。运行时自动寻找 Python 3.8+，支持用 `TRACE_PYTHON` 指定解释器。

| 操作 | 启动器的处理 |
| --- | --- |
| 安装 | 将 `TokenTrace.bat`、`launcher.py`、`TokenTrace.ico`、`tt.cmd` 和 `VERSION` 放入 `%LOCALAPPDATA%\TokenTrace`，内容未变的文件不重写 |
| 迁移旧版 | 更新桌面和开始菜单的 `Token Trace.lnk`，使其指向安装目录里的 `TokenTrace.bat`。忽略旧版留下的空文件 `.shortcut-done`，注册成功后才写入目标路径和构建指纹 |
| 注册 `tt` | `windows/install-shortcut.ps1` 只更新当前用户的 PATH，保留原有目录、变量和注册表值类型，并通知 Explorer |
| 双击启动 | 通过 `/health` 核对服务标识、版本和 `X-Token-Trace-Source`。相同构建直接复用。旧版没有指纹时，核对服务身份和版本后再切换，不覆盖更高版本 |
| 查询与后台启动 | `tt`、`q` 和 `start` 都复用已有服务。未安装的 BAT 需要启动服务时，按需写入 `portable\launcher.py`，不改已安装的程序 |

安装、升级和修复命令见 [Windows 安装与迁移](INSTALL.md#windows-安装与迁移)。

- 图标源是 `scripts/make_icon.py`（Pillow 生成 16–256 七档 ico），
  Linux 侧同一份设计装进 hicolor 主题；`windows/install-shortcut.ps1` 也优先用它；
- **图标与签名**。BAT 内嵌的 `.ico` 供快捷方式使用。批处理文件没有独立的程序图标，也不支持 Authenticode 签名。用 Release 附带的 `SHA256SUMS` 核对文件完整性。`windows/sign-release.ps1` 是给维护者用自有证书签 `.ps1`
  的可选入口，仓库不附带任何证书；更多细节参阅 [LIMITS.md](reference/limits.md)。
- Windows 真机复测范围见[部署与显示](reference/limits.md#部署与显示)。

### 从源码重建

```bash
python3 scripts/make_icon.py         # -> assets/TokenTrace.ico / token-trace.png
python3 scripts/build_win_bat.py     # -> dist/TokenTrace.bat（自动内嵌图标）
./scripts/build_deb.sh               # -> dist/token-trace_<VERSION>_all.deb（需 dpkg-deb）
python3 scripts/build_deb.py         # 无 dpkg-deb 时（如 Windows）的等价构建，纯标准库
cp dist/token-trace_<VERSION>_all.deb dist/token-trace_all.deb  # 固定别名
python3 scripts/make_checksums.py    # -> dist/SHA256SUMS
```

版本号统一放在 `scripts/VERSION`。`dist/` 与 `.build/` 不入库。
`build_deb.py` 直接读取 `build_deb.sh` 的 heredoc 作为唯一内容来源，再用标准库写出
ar + `control.tar.gz` + `data.tar.gz` 容器，因此与 `dpkg-deb` 产物同构、不会两处维护漂移；
它只用于「本机没有 `dpkg-deb`」的场景，Linux 发版仍以 `build_deb.sh` 为准。
tar 成员与 gzip 容器头的 `mtime` 都固定为 0（`GzipFile(..., mtime=0)`），同输入两次
构建字节一致，可用 `sha256sum` 复核。校验：`dpkg-deb -c dist/token-trace_<VERSION>_all.deb`。

### 可选 Python 命令包

本地命令包 `token-trace-local` 只注册 `tt`。在仓库根目录运行 `python3 -m pip wheel --no-deps --no-index --wheel-dir dist .` 可生成 wheel。它不在 GitHub Release 的四件固定附件内，也不会发布到 PyPI。

构建使用[仓库内的 PEP 517 后端](https://peps.python.org/pep-0517/#in-tree-build-backends)，按 [wheel 规范](https://packaging.python.org/en/latest/specifications/binary-distribution-format/)写入清单与哈希。模块与 BAT 共用显式白名单，另带版本、技能和完整许可证。程序文件位于 `token_trace_local/` 内，不向安装环境暴露顶层 `core`、`server`、`sources` 和 `scripts` 包。

### 发布到 GitHub

1. 同步 `scripts/VERSION`、README 和 API 文档，在下方新增本版更新说明。运行 `python3 -B scripts/test_docs.py` 检查文档、相对链接与发行清单。完成测试并确认提交后推送对应的 `v<版本>` 标签。
2. 在 Actions 的 `Release packages` 中确认标签试构建成功。此时只校验安装包和清单。
3. 维护者在配置了 `gh-release` 的环境运行 `./scripts/release.sh`，也可在 GitHub 上从该标签发布 Release。带 `-` 后缀的版本由脚本标记为预发布。
4. 发布触发同一个工作流，从标签重新构建并上传四个附件。核对 Actions 结果和附件清单后再分发链接。工作流不会覆盖已存在的同名附件。


## 版本与更新

仓库版本号保存在 `scripts/VERSION`。已发布版本和附件以 [GitHub Releases](https://github.com/The-garden-of-sinner/token-trace/releases) 为准。

### v2.3.2（2026-12-31）性能收口、终态识别与交接审计

- **启动与分析提速**　压缩 `tt` 固定启动开销（pyc 预编译、轻量 loopback HTTP、懒导入与解析缓存），自实现流式响应读取器不再导入 `http.client`；排行改用列式单趟 Top-K，索引缓存升级位图倒排与二进制尾段，聚合、检索、历史读取与进程池调度一并优化。首页预计算热力图色阶并缓存 `session_cost`，环图切平台动效与布局更稳。
- **原生终态与来源修复**　WorkBuddy 解析 `acp-terminal-state` 轮次终态与 `rawResponse.exitCode`，旧版无终态会话按带 usage 的最终答复弱推断结束，交接与 `tt wait` 优先使用原生状态；Antigravity 保留并行工具完整列表并推断压缩边界、配对失败工具结果，DSH、ZCode 与 Codex 的来源、退出码与命令摘要同步补齐。
- **交接与审计**　新增 `tt audit` 断言审计与一次性慢查询预估提示；交接单前 3 条待验证项附脱敏证据摘要，补齐多分片来源与压缩边界。WorkBuddy 写回执按文件比较路径，兼容 Windows 分隔符与盘符大小写。
- **价目表与界面**　2026-12-31 复核价目表，支持 DeepSeek 峰谷与 Gemini 引导价切换；首页页眉重排时间筛选，统计口径加标签，设置菜单重扫行改用悬浮说明。
- **回归与兼容**　新增 Linux 与 Windows 回归及合成自检工作流，Windows 快捷方式改用 `ShellLinkObject` 支持非 ANSI 路径，CI 注解与演示数据统一 UTF-8 输出。

### v2.3.1（2026-12-28）轮次等待、跨 Agent 接力与日期筛选

`tt wait` 可等待指定会话的一轮工作结束，返回状态、时间和可核实的正式答复。适合一个 Agent 执行任务、另一个 Agent 等待并复查结果的场景。

```bash
tt sessions --here
tt wait SID --reply --json
```

将 `SID` 替换为目标会话的完整 ID。请求已经发出时等当前轮，投递前建立观察起点时加 `--next`。轮次结束后仍需核实测试与 CI 结果。

#### 轮次与接力

- **长会话**　按原生轮次合并 Codex 多文件记录，区分主线程与子线程。持续写入或尾部消息先到时保留已核实的观察起点，避免错取上轮答复。
- **续等**　超时后用 `meta.wait_cursor` 继续等待原目标。确认终态后用 `meta.next_cursor` 顺序接收下一轮。两者均传给 `tt wait SID --cursor CURSOR --reply --json`。
- **结束证据**　Codex 和 DeepSeek Harness 支持按原生事件确认终态。证据不足时返回 `unknown`。显式开启 `--allow-idle` 才允许静默候选，候选不附确认结束时间。
- **接力核对**　`tt relay` 通过原始轮次与一次性编号核对 Codex 首轮回执。用户插话时停止验收并保留复核入口。消息投递和唤醒由宿主负责。
- **只读接口**　新增 `GET /api/s/<sid>/turn-status`。MCP 通过 `--with-wait` 显式启用短等待，结果不含答复正文。会话转为私密后停止提供后续记录。

#### 交接、界面与文档

- 交接单在 CI 日志后发现本地提交列表时提供回查块号。`tt handoff --here --lang en` 支持英文交接，保留原文引用。
- 首页选择起止日期时保留另一端。默认按调用日切分跨天用量，也可按修改日查看整段会话。「仅公开」范围便于与 API 对账。
- 增加中英文离线示例。`tt demo --html handoff.html` 生成单文件练习，`tt demo --relay` 回放不同消息顺序，均使用虚构记录。
- 双语 README 恢复快速开始和常用提示词。使用指南、API 详情、技术参考、配图和示例分目录维护。两个 deb 构建入口共用文档清单。
- Linux 启动器在替换常驻进程前核对 WorkBuddy 目录访问能力，避免因启动环境权限差异导致会话来源缺失。

### v2.3.0 跨 Agent 工作交接与开销对照

- 在项目目录运行 `tt handoff --here`。只有一个匹配时直接查看；有多个会话时先选 SID。交接单区分已完成、曾失败和待验证，保留回查原文的块号。
- 会话页新增「工作交接」「工具开销」「用量对照」。交接单可以手动复制到本机其他 Agent，仍含会话 ID 和部分文件名。公开分享时可预览只含数字与固定说明的 SVG。
- 压缩后可直接回查前后两条用户请求。交接单关联 Codex 后台轮询和 WorkBuddy 任务回执，区分并发运行、失败后复测及测试期间的修改。脚本输出、执行状态和历史 Git 回执分开判断。
- 用 `tt waste --here --priority` 核查重复操作与大型返回。再用 `tt compare --here --days 7` 检查相邻两期的输入、未命中和重试。累计携带量是估算值，不代表实际可省费用。
- 新增双语 README 和离线 `tt demo --handoff`。演示使用虚构会话，不扫描本机历史，也不启动服务。升级后先从新启动器打开一次应用，再用新版查询命令。
- 已有 uv 或 pipx 时，可在源码根目录用 `uv tool install --offline .` 或 `pipx install .` 安装本地 `tt`。
- 可选 `tt mcp --sid SID` 仅向 stdio 客户端提供已绑定会话的交接与开销线索。用 `tt mcp --demo` 先体验虚构会话。

### v2.2.1（2026-12-26）跨会话接续与工具分析

- Windows 和 Linux 安装包新增 `tt`。在项目目录运行 `tt sessions --here`，用 `tt brief SID` 读取最近的需求、改动和验证记录。`tt around` 可查看原文上下文，`tt timeline` 支持增量读取。
- 用 `tt actions --file` 查文件操作，`tt commands --failed` 查失败命令，`tt tree` 看主会话与子代理的合计用量。`tt carry` 和 `tt waste` 帮助定位反复携带的内容和重复操作，数量为估算值。
- Windows 双击新版 BAT 会更新用户目录下的程序和快捷方式。新开终端即可运行 `tt`。五个来源中的同一 Windows 目录统一展示和筛选，原始工作区的隐私规则分别生效。
- 支持 Codex 归档会话与压缩标记。修复活跃会话刷新、旧摘要复用和工作区隐私缓存脱敏。SQLite 索引升级到 v4，旧库在可写模式下重建，只读模式下回退到内存。未启用磁盘缓存的用户无需操作。

### 早期版本

- **v2.2.0（2026-12-24）Agent 技能接入、启动器无 curl 化与性能/缓存优化**：
  - **Agent 接入与技能**：新增 `skills/token-trace/SKILL.md`（简称 `tt`，先探活再取数、无头拉起、场景到端点）与 `/skill` 离线导出、设置菜单入口；README 重组并统一「双模式」术语、五个平台名斜体与隐私模式说明。
  - **架构与启动器**：`trace_server.py` 拆分出 `server/` 子包（`theme.py` / `views.py` / `analytics.py` / `routing.py`）；`start.sh`、deb 入口与 `core/desktop.py` 新增 `status` / `stop`，改走纯 Python HTTP 并校验 `Server: TokenTrace/`、以 `POST /shutdown` 精确停服，不再依赖 curl/pkill；Windows 单文件 bat 支持 `start` 无头启动、首次运行自动创建快捷方式。
  - **性能与缓存**：静态 CSS 预压缩 gzip（`/perf` 持久化开关、`TRACE_NO_GZIP=1` 可关闭、懒压缩）；JSON 响应改紧凑序列化；批量倒排/索引查询、零解码补建 ngram、调用排序 heapq、CSV/JSONL 真流式导出、单次 mmap 与去重预筛；聚合与工具排行优化、可选缓存偏好持久化。
  - **界面与索引**：首页页眉 / 热力图 / KPI / 工具栏视觉优化与加载衔接动画，纯 CSS `conic-gradient` 环图；新增时间范围筛选与热力图按月裁剪；首页金额口径统一为 `_scan_acc` 快速扫；修复演示数据 assistant 最终回答重复计 usage 并重拍 `docs/demo*.png`。
  - **发行与校验**：新增固定别名 `token-trace_all.deb`（`releases/latest/download/token-trace_all.deb` 永久直链，与当前版本 deb 字节相同）；`SHA256SUMS` 覆盖全部附件，校验命令改为 `sha256sum -c --ignore-missing SHA256SUMS`；`release.sh` 上传四个附件。
  - **自检**：真实目录 609 项、演示模式 608 项全过。
- **v2.1.19（2026-12-22）分析接口增强、并发/性能收口与许可证变更**：
  - **新增分析端点**：`/api/analytics/aggregate` 服务端分组聚合（8 维度、`meta.totals` 全量合计、LRU 缓存）、`/api/rank` 排行 JSON 分页、`/api/schema` 机器可读字段字典；`/api/analytics/calls` 新增 `sort`/`order` 排序与 `format=csv|jsonl` 流式导出（上限 100000 行）；`/api/stats` 新增 `ws` / `from` / `to` 会话级筛选与 `meta.units` 量纲；`/api/sessions` 新增筛选 / 分页 / 字段投影，新增 `/api/s/<sid>/diagnose`；`ROUTE_SPEC` 39 → 42 条（20 HTML + 22 JSON）。
  - **性能与并发**：`CallRows` 预计算逐调用 `cost` 列；`CALC_LOCK` 收窄为只包衍生缓存读写，快照与排序移到锁外；衍生缓存统一为 `OrderedDict` LRU（溢出逐出最旧条目）；`/api/sessions` 缓存改为 LRU + 8 MB 预算。
  - **口径与修复**：统一 `cost` 口径（`/api/sessions[].cost` 与 `/api/stats`、逐调用 `pricing.cost_cny` 一致）；Antigravity 推理档位后缀归一；价目表与汇率复核；页眉设置菜单、极速启动 / 切平台视觉与解析缓存提速。
  - **许可证**：由 MIT 改为 MITNC-1.0（MIT + NO CLAUDE，source-available，非 OSI 开源）。
  - 隔离语料自检 **578 项全过**；同步刷新 `docs/API.md` `9.1 / `9.2 本机实测数据。
- **v2.1.18（2026-12-17）检索与索引全面优化**：
  - **检索**：4 KB Bloom 预筛、行级分块早停、Codex/AGY 早停块检索、`/find` 行缓存透传；检索默认 80 条（`limit` 可调至 500）、单会话默认 4 条（`per` 可调，`0` 不限）与分页；冷启搜索 `trace` 4.2s→0.57s、`性能` 4.4s→0.93s、`token` 0.68s→0.39s；`/find` 首访约 5.6–5.8 s。
  - **静态资源与骨架**：CSS 拆分同源强缓存 `/static/*.css`，流式响应先出 60 fps 动效骨架再补正文；首页约 68 KB。
  - **索引与内存**：light 阶段外部源摘要复用到 deep；新增可选 `--cache-db` SQLite 持久化缓存与 `/perf` 设置页（默认关闭零写盘）；默认不再构建本地 Bloom / 常驻后台池，deep 18.6→13.5 s，稳态内存约 148 MB。
  - **修复与自检**：修复 9 处前端交互、API 契约与并发锁问题；隔离 `--cache-db` 自检的外部源目录与父进程枚举；自检 469 项全过；单文件 `TokenTrace.bat` 内嵌模块补齐 `core/bloom.py`、`core/index_cache.py`（17 个模块）。
- **v2.1.17（2026-12-14）索引列式化与检索提速**：`rows_b` / `rows_c` 由逐行 dict 改为列式 `BlockRows` / `CallRows`（`array` + intern 字符串 + 48 B 行视图，保持 dict 下标与 `.get()` 兼容），大幅压缩排行与工具明细的常驻开销；`/find`、`/search`、`/api/analytics/calls` 与工具统计改走索引行与并行行扫描；Antigravity 的 protobuf 解析改为按字段挑选、紧凑 transcript 优先且时间戳走 15 分钟分桶缓存；JSON 契约不变；自检 422 项 / 失败 1（既有首页 HTML 超 96 KB 硬闸）
- **v2.1.6（2026-12-13）隐私模式、全链路性能重构与 Windows 多核并行**：
  - **隐私模式与桌面入口**：新增会话 / 工作区隐私模式与本机密码校验（关闭隐私验证密码，API 与跨会话统计全链路隔离）；单平台月历热力图增加当日分模型输入 token 统计；桌面启动器按源码指纹自动复用或重启进程。
  - **全链路性能重构与即时加载**：索引与摘要/排行行合并单趟扫描、两段式冷启动 + 零拷贝 `mmap` 轻索引（WorkBuddy `scan_light` 跳过大行 `arguments`/`content`，Codex 跳过 `event_msg` 与非块类 `response_item`）、UTF-8 字节级精确 `est_tokens`、15 分钟分桶 `day_key`、`/tools` 与 `tool_calls` 改读索引行、`/api/sessions` 剔除内部明细字段；修复轻索引期间持锁等 `_deep_ev` 的 300s 死锁、流式视图提前重置 `PUBLIC_VIEW`、外部源 TTL 丢失摘要等并发/口径问题；`/`、`/stats`、`/rank`、`/tools`、`/search`、`/find` 均支持零脚本流式加载动画。
  - **Windows 多核并行与启动器提速**：`gen_trace` / `trace_server` 放开跨平台 `spawn` 进程池（LPT 大文件优先 + 小文件分批，Windows 封顶 8 worker），单文件 `TokenTrace.bat` 补 `__main__` 保护支持内存模块多进程并行且探活改 50ms 轮询。
  - **文档重构**：README 从 100 KB 收敛为入口页，功能、架构、数据口径、实测、限制、发行分拆至 `docs/*.md`。
- **v2.1.5（2026-11-29）远程部署修复与文档对齐**：`--host 0.0.0.0 --token` 下 `/shutdown` 与 `/download` 原先因同源校验把 Host 钉死 loopback 而恒 403（与 `main()` 允许的远程启动形态互斥），现改为 Host 非 loopback 时以合法令牌为准：跨站 Origin 仍拒、无令牌仍拒，DNS rebinding 不受影响；`--no-update-check` 的 help 与“默认不查”对齐。README 修六处漂移：宽表 16 → **18 列**、`PAGE_SESSIONS` 40 → **32**、deb “两个 `.py`” → 3 个顶层 py + `sources/` + `core/`、bat “两个文件” → 12 个运行期模块、四源 → **五源**并补 `AG_HOME`、`src=` 补 `antigravity`、Windows 真机验证陈述统一；配置表补 `--idle-timeout` / `--no-update-check`；`docs/figure/architecture.mmd` / `.svg` 补 Antigravity 数据源。自检 302 → **310 项**（新增文档一致性与同源校验用例）
- **v2.1.4（2026-11-28）DSH 工具字段修复**：真实 DSH 的工具参数在 `data.arguments`、工具返回在 `data.message.content[].text`，旧代码只读 `data.input` / `data.content`，导致 563 个工具参数块与 563 个工具返回块全部是空 `{}`；`callId` 藏在 `message.toolCallId` / `message.source.callId`，旧代码读不到只能退到 `last_tool` 猜工具名。三处改为真实字段优先、旧简化写法兼容；调用切分与轮次口径不变。自检 **302 项全过**
- **v2.1.3（2026-11-27）Antigravity 新版数据源**：适配 v2.35.1 起把调用写到 `brain/<sid>/transcript_full.jsonl` 的变化，恢复 11/26–27 的调用与热力图；修复 `gen_metadata.idx` 被误当 step 索引导致整段会话挤到同一天的问题；transcript 完整覆盖时优先使用，老会话回退 gen，空模型名按调用序号补齐；缓存键纳入 WAL 与 transcript 签名。自检 **300 项全过**
- **v2.1.3 价目表补齐**：新增 Gemini 4 Neon、Claude Sonnet 5.5（含点号别名）、hy4-flash；hy4-flash 原先被 hy4 前缀匹配成 12 倍价，已修正；无独立公开价的 Antigravity 路由后缀标 `approx`
- **v2.1.2（2026-11-23）**：三张演示配图按当前界面重拍（首页月历、会话概览、成本三段拆分与工具未命中归因的全局统计），价目表补入 GPT-6.2 / Gemini 3.8 Flash / Kimi K3.1 Pro / Hy3 等新模型并标清引导价与无官方按量价的口径；修 Windows 自检的安装指引断言与单文件 `status` 子命令的超时参数。自检 **295 项全过**
- **页眉与更新交互**：版本区顺序改为「当前版本 → 检查更新」，去掉外链箭头；检查结果不再单独出页，改为原页 `:target` 浮窗（有可用更新 / 已是最新 / 失败 / 已禁用四态），有新版本时按钮显示「有可用更新 vX」；检查回跳跳过首页「会话解析中」启动层；更新胶囊上下收紧；首页平台环图例按输入 token 降序，与单平台按模型环对齐。自检 **265 项全过**
- **DSH 适配器修复**：按 `session-<id>` 父目录定位会话，点开单个会话不再解压全库；助手回复写入调用 `out`，输出全文与 `scope=outputs` 搜索可用；`tool/result` 块标签带工具名；日期统一走 `core.text.day_key()`；子代理补 `root` / `agent_reqs`，首页可自动折叠挂载；`_PARSED` 缓存加 4096 上限清理
- **版本比较修正**：`_ver_key()` 固定补齐四位主版本并加正式版权重位，预发布版现在能识别同名正式版更新；版本号收敛为标准三段式 `2.1.0`
- **平台筛选文案**：`/search?src=` 概览改用友好平台名（如 `Codex`、`DeepSeek Harness`），会话数仍按该平台实际参与扫描的结果计
- **deb 打包修正**：`build_deb.sh` 补打 `core/` 包，修复安装后启动即 `ModuleNotFoundError: core` 的问题
- **演示与自检收尾**：合成数据补齐模型名写法变体、压缩点 token 骤降与跨自然日会话；越界检索词改为从样例正文动态提取；演示模式隔离全部外部源数据目录，避免真实会话混入
- **时间戳口径统一**：`core.text._ms` 支持 ISO8601 字符串（Codex rollout 用），`sources/codex.py` 删除局部实现改为复用公共函数
- **接口文档补全**：`docs/API.md` 补齐 `src` / `cost` 字段与 `?src=` 参数说明，字段数由 16 更正为 18

v1.4.0 及更早的变更（Antigravity 接入、月历热力图、环图闭合弦修复、DSH 与跨平台解压等）见 Releases。

每个版本的完整变更（修复细节、自检项数、产物校验值）都在 GitHub Releases，按 tag 倒序排列：

**→ [github.com/The-garden-of-sinner/token-trace/releases](https://github.com/The-garden-of-sinner/token-trace/releases)**

**页内更新入口**：页眉最右上角（面包屑行右侧）是「自动检查更新」开关与版本区（当前版本 +「检查更新」），
与标题行右侧的平台切换分在两行，不再挤在一起。**新安装默认关闭**，手动开启后本次进程才查；开关开启时
点一下即关，关闭时点一下弹确认层，写明「约几 KB 流量、不上传任何本地数据」，确认后才开启
（纯 CSS `:target` 显隐，取消链接 `href="#"` 即收起，全程零脚本）。点击「检查更新」在本页
主动比对版本，查完 303 回原页弹结果浮窗；有新版本时按钮变成「有可用更新 vX」，浮窗里给 Releases 入口。
当前版本同时显示在页眉胶囊里，页脚写的是 `token-trace vX`，后面跟 © 署名「大晋帝国之谶」与知乎 / GitHub 两个主页链接。
开启后查到新版（5 秒超时）就在页面顶部出一条窄提示，直达对应 Release 页。零写盘，不记住上次
选择，每次启动都回到默认关闭。

- **可选下载并校验，但不自动安装**：浮窗里的「下载到本地」会把对应 `.deb` / `.bat` 与 `SHA256SUMS`
  下到 `~/Downloads/token-trace-updates/`，逐字节比对 SHA256 后才落盘，然后只给出安装命令
  （Linux `sudo dpkg -i …`，Windows 关闭服务后替换 `.bat`）。不执行 root 安装、不覆盖运行中的文件，
  避免把更新做成一条远程代码执行路径。下载目录可用 `TRACE_DOWNLOAD_DIR` 改。
- **访问不了 GitHub 时可用镜像**：启动时设 `TRACE_MIRROR=https://ghfast.top`（或任意兼容
  `前缀/https://github.com/...` 的加速服务），检查与下载都会走该前缀；浮窗失败提示里也会给出这条命令。
  镜像由第三方提供，只影响下载来源，SHA256 校验仍然照做。
- **唯一的自动外联**：启动/手动检查只请求 `api.github.com` 的 `releases/latest`，不带任何本地数据，结果只写内存
  （不落盘、不缓存到磁盘、不参与页面渲染）。只有用户点「下载到本地」才会额外请求 GitHub 资产与 `SHA256SUMS`。
  失败静默，页面上不出现任何错误提示。
- **可整条关掉**：`--no-update-check` 或环境变量 `TRACE_NO_UPDATE_CHECK=1`。
- **版本号只有一个来源**：`scripts/VERSION`。deb 把它装到 `/usr/share/token-trace/VERSION`，
  单文件 bat 用 `set TRACE_VERSION=%VER%` 传入，源码运行直接读仓库里的那份；都没有时回落
  `dev`，开发快照不参与新旧比较（既不提示更新，也不会被当成「比线上新」）。更多细节参阅上一节「从源码重建」。
