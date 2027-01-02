# 配置与隐私

[安装与启动](../INSTALL.md) · [数据目录](../reference/data.md#默认读取位置) · [隐私模式](#隐私模式) · [索引缓存](#索引缓存) · [性能选项](#性能选项)

## 服务参数

启动器默认监听 `127.0.0.1:8765`。下表的长参数传给 `trace_server.py`。用启动器时可设置对应环境变量。直接运行 Python 时用 `--port` 指定端口。

| 参数 | 环境变量 | 默认值与用途 |
| --- | --- | --- |
| `--port` | `TRACE_PORT` | `8765`，启动器与查询命令使用同一端口 |
| `--host` | — | `127.0.0.1`，绑定非本机地址必须同时配置令牌 |
| `--token` | `TRACE_TOKEN` | 默认空。设置后所有请求都要鉴权。脚本优先用 `Authorization: Bearer`，启动器遇到非 ASCII 令牌会回退到 URL 编码的 `?token=`。勿分享带令牌的链接 |
| `--idle-timeout` | `TRACE_IDLE_TIMEOUT` | 默认 36000 秒，空闲 10 小时后停止。设为 0 可关闭 |
| `--no-update-check` | `TRACE_NO_UPDATE_CHECK=1` | 新安装默认不自动检查。设此项禁用检查，界面开关仅对当前进程有效 |
| — | `TRACE_NO_BROWSER=1` | 启动服务时不打开浏览器 |
| — | `TRACE_PYTHON` | 为 Linux 启动器或 Windows 单文件版指定 Python 3.8+ 解释器 |
| — | `TRACE_MONITOR_URL` | 同机监视器地址，默认 `http://127.0.0.1:8791/`。置空关闭探测 |
| — | `TRACE_MIRROR` | 自定义更新下载镜像前缀（如 `https://ghfast.top`），校验规则不变 |
| — | `TT_EXCLUDE_SID` | 命令行环境变量：逗号分隔的默认排除会话列表，自动合并到所有跨会话 `tt` 查询（不影响单会话命令） |

Windows 源码启动器使用 `-Port`、`-NoBrowser`、`-Token`（别名 `-ShutdownToken`）和 `-WorkBuddyHome`。各平台的数据根目录可[单独指定](../reference/data.md#默认读取位置)。

## 隐私模式

会话默认公开，这里的公开指本机服务的可见范围。首页可为单个会话或整个工作区启用隐私。新会话继承工作区设置，单独设为隐私的会话在工作区恢复公开后仍受保护。同一 Windows 目录有多种写法时，可在分组标题下按原始路径分别设置。

| 查看位置 | 隐私会话的可见范围 |
| --- | --- |
| 首页与会话概览 | 保留汇总数字。选「仅公开」可排除隐私会话 |
| 网页详情、检索和排行 | 详情返回 404，检索和排行跳过 |
| JSON API、CLI 和 MCP | 列表、宽表和聚合均排除，按 SID 读取返回 404 或不可访问 |

**开启隐私无需密码，关闭时须验证。** 验证只对本次提交的目标有效。配置缺失、损坏或密码错误不会解除隐私。在自己的本机终端执行下表对应命令。首次输入两遍新密码，改密需先输入当前密码。输入会隐藏，修改立即生效。

| 运行方式 | 密码配置命令 |
| --- | --- |
| Linux 源码 | `./start.sh privacy-password` |
| Linux deb 安装版 | `token-trace privacy-password` |
| Windows 单文件版 | `TokenTrace.bat privacy-password` |
| Windows 源码 | `.\windows\start.ps1 privacy-password` |
| 直接运行 Python | `python3 -B trace_server.py --set-privacy-password` |

- 开关通过本机同源网页操作，设置在重启后保留。Linux 默认存到 `${XDG_CONFIG_HOME:-$HOME/.config}/token-trace/session-privacy.json`，Windows 使用 `%LOCALAPPDATA%\TokenTrace\session-privacy.json`，也可用 `TRACE_PRIVACY_FILE` 指定文件。
- 密码通过终端配置、通过本机网页的 POST 表单验证。程序只在规则文件旁的 `.verifier` 文件保存随机盐和 PBKDF2-HMAC-SHA256 校验值。输入的密码只在校验期间由本机进程处理，明文不会写入配置、URL 或服务日志。备份配置时同时保存规则文件与校验文件。多个服务共用同一配置时会同步规则。
- 隐私规则只影响 Token Trace 提供的访问。客户端源日志、SQLite 和已生成的静态页由本机文件权限保护。对外部署反向代理时，在代理上屏蔽 `POST /session-privacy`，隐私开关继续通过本机地址管理。

## 索引缓存

| 参数 | 环境变量 | 用途 |
| --- | --- | --- |
| `--cache` | — | 全文 LRU 的会话数，默认 0，按会话数和设备内存自适应 |
| `--cache-mb` | `TRACE_CACHE_MB` | 内存预算上限，单位 MB。默认 0 自动探测，调小可能增加重复解析 |
| `--warm` | — | 在预算内预解析最近会话，减少首访时的解析 |
| `--cache-db [路径]` | `TRACE_INDEX_CACHE` | 默认关闭。省略路径或环境变量设为 1 使用系统缓存目录，也可指定目录或文件 |

`/perf` 管理独立 SQLite 索引。缓存包括摘要、行前缀、自适应 Bloom 和 n-gram 倒排表（posting 按稀疏列表或位图编码）。现行格式为 `SCHEMA_VER=14`。可写旧库升级时重建，严格只读模式遇到旧库则回退到内存。

磁盘缓存使用自动模式（`auto`）时，Codex 的文件解析结果和会话摘要分表保存。首次建库请等后台索引完成，再次启动即可复用未变的文件。隐私会话不写入这两张表，其他来源的隐私摘要仅保留脱敏汇总。详见[索引与检索实现](../reference/architecture.md#原文检索)。

禁止写入源码或会话目录。已有文件须为本程序数据库，检查 SQLite 头、表清单和 `meta.schema_ver`。存在 `app` 标记时须为 `token-trace`。无法确认归属时拒绝写入与删除，返回 `/perf?err=foreign_db`。

## 性能选项

以下为对照排查用环境变量，设为 `1` 生效。性能影响取决于设备和数据量，参阅[实测数据](../reference/benchmarks.md#索引与缓存的取舍)。

| 变量 | 效果 |
| --- | --- |
| `TRACE_NO_PERF_OPT` | 关闭静态 CSS 强缓存和离屏延迟渲染，改用内联样式 |
| `TRACE_NO_GZIP` | 关闭静态 CSS 预压缩，设为 `0` 强制开启，覆盖页面偏好 |
| `TRACE_NO_LINESCAN` | 禁用只解码命中行的检索方式 |
| `TRACE_NO_PREFILTER`、`TRACE_NO_EXTSCAN` | 前者禁用字节预筛，后者仅关闭 Codex 和 DSH 的预筛 |
| `TRACE_NO_TRIM` | 禁用 Linux 清缓存后的 `malloc_trim` |
| `TRACE_NO_ROWS` | 省去索引中的块行和调用行，部分排行和分析需重新解析 |
| `TRACE_NO_LIGHT_INDEX` | 等全量索引完成再显示首页 |
| `TRACE_NO_PARALLEL` | 停用多进程扫描和检索。内存紧张时可用它串行核查全库开销 |
| `TRACE_WARM_LOCAL` | 仅预热 WorkBuddy 主源，其他来源按需解析 |
| `TRACE_NO_WARM_PARALLEL` | 外部源预热改为串行 |
| `TRACE_NO_FIND_PARALLEL` | 禁用 `/api/find` 多文件并行检索 |
| `TRACE_FORCE_SPAWN` | Linux 上禁用 `fork` / `forkserver`，强制回退 `spawn` 进程上下文 |
| `TRACE_NO_WARM_BG` | 禁用启动后的后台预热 |
| `TRACE_SKIP_SUBAGENTS` | 跳过 Codex 子代理（`thread_spawn`）的 deep 摘要、Bloom 与跨会话检索，仅保留轻索引账单；默认关闭，也可在 `/perf` 切换 |
| `TRACE_WARM_FULL` | 将完整派生对象放进 LRU，增加常驻内存 |

## 分页与显示上限

| 常量 | 值 | 含义 |
| --- | --- | --- |
| `PAGE_TURNS` / `PAGE_CALLS` / `PAGE_BLOCKS` | 20 / 40 / 40 | 各列表每页条数 |
| `PAGE_SESSIONS` | 32 | 首页会话列表每页条数 |
| `PART_CHARS` | 12 000 | 全文每片字数 |
| `SEARCH_MAX` / `API_MAX_LIMIT` | 80 / 500 | 搜索默认返回上限 / API 单次返回上限（`limit` 可调） |
| `SEARCH_PAGE` / `SEARCH_PER_SESSION` | 50 / 4 | 每页命中数 / 单会话默认最多条数（`per` 可调，`0` 不限） |
| `FIND_MAX_BLOCKS` | 40 | 块检索结果每页块数 |
| `FIND_MAX_HITS` / `FIND_MAX_PARTS` | 500 / 60 | 单块最多记录多少处命中 / 导航最多列多少片 |
| `FIND_CACHE_MAX` / `FIND_CACHE_TTL` | 8 / 60 s | 检索结果缓存条数与有效期 |
| `HL_MAX` | 200 | 单片最多高亮多少处（控制单页体积） |
