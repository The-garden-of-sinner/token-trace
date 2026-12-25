---
name: token-trace
description: 通过本机 token-trace（简称 `tt`）只读 JSON API 查询 WorkBuddy / Codex / ZCode / DSH / Antigravity 会话记录：跨会话接续任务、读取跨 Agent 评审结论、上下文压缩后找回原文、审计工具/插件开销及逐调用 token / 积分 / 成本与缓存命中。当用户提到 token-trace、`tt`、8765、会话用量/积分/成本、某工具/插件占多少上下文，或让 Agent 读一下某平台做过的 XXX 再接着改时使用。
---

# Token 轨迹（token-trace / `tt`）

只读查询本机 `127.0.0.1` 上的 AI 编程会话轨迹，替代把大段历史粘贴进提示词或往仓库写交接/评审 `.md`。

## 1. 先探活，未运行再无头拉起

不要假设 `8765` 已经在跑，也不要先去扫原始文件。

```bash
PORT="${TRACE_PORT:-8765}"
BASE="http://127.0.0.1:$PORT"
# 若 TRACE_TOKEN 含中文等非 ASCII 字符，请改用 URL 编码的 ?token=... 参数（HTTP/1.1 请求头限 latin-1）
AUTH=(); [ -n "${TRACE_TOKEN:-}" ] && AUTH=(-H "Authorization: Bearer $TRACE_TOKEN")

# 唯一可信的探活判据：HTTP 200 且响应头含 Server: TokenTrace/...
curl --noproxy '*' -sS -D - -o /dev/null "${AUTH[@]}" "$BASE/api/health"
```

- **必须在响应头里看到 `Server: TokenTrace/...`**（只看 200 会误认占用端口的其它服务）。
- 本机请求一律绕代理（`curl --noproxy '*'`，Python 用 `http.client` 或 `ProxyHandler({})`）。
- 没在运行时，按当前环境**无头启动**（幂等、不弹浏览器）：
  - Linux 源码：`TRACE_NO_BROWSER=1 ./start.sh`（状态：`./start.sh status`）
  - Linux deb：`TRACE_NO_BROWSER=1 token-trace`（状态：`token-trace status`）
  - Windows 源码：`.\windows\start.ps1 start -NoBrowser`（状态：`.\windows\start.ps1 status`）
  - Windows 单文件：`.\TokenTrace.bat start`（状态：`.\TokenTrace.bat status`）
- 服务默认无访问 10 小时后自动退出（`TRACE_IDLE_TIMEOUT`），每次新任务先重新探活。
- **失败处置**：

| 现象 | 含义与动作 |
| --- | --- |
| 连接被拒 | 服务未启动 → 按上面命令无头启动一次，再探活 |
| 200 但 `Server:` 不是 `TokenTrace/` | 端口被其它程序占用 → **停下告知用户，不要擅自换端口另起实例** |
| 401 / 403 | `TRACE_TOKEN` 未传或不符 → 询问用户或检查环境变量，不要猜令牌 |
| `/api/s/<sid>` 等返回 404 | 可能是**隐私模式**屏蔽，也可能是 `sid` 不存在 → 当作不可访问汇报，不要绕路读磁盘 |
| 响应 `ok: false` 或非 2xx | 视为错误并停止基于该结果的统计，不要当空数据继续算 |

## 2. 按任务选接口（全量 22 个只读 `GET` 端点）

### 定位与诊断
| 端点 | 用途 |
| --- | --- |
| `/api/health` | 探活、版本、会话数、`index_ready` / `deep_ready`、`write_files` |
| `/api/sessions?src=&from=&to=&ws=&model=&compact=&fields=&offset=&limit=` | 会话列表与筛选（`src`: `workbuddy`/`codex`/`zcode`/`dsh`/`antigravity`；`limit=0` 返回全部） |
| `/api/search?q=&sid=&src=&scope=&from=&to=&limit=&per=` | 跨会话全文搜索（`scope`: `all`/`blocks`/`outputs`/`turns`；默认 `limit=80`、`per=4`） |
| `/api/find?q=&sid=&src=&from=&to=&offset=&limit=` | 行级按块精确检索，定位原句、报错或决策点（返回命中块与分片） |
| `/api/s/<sid>/diagnose?detail=0` | 命中率对比与冷启动骤降诊断；`detail=0` 纯内存不解析全文 |

### 单会话取证（先摘要 → 再单轮/单次 → 最后按分片读原文）
| 端点 | 用途 |
| --- | --- |
| `/api/s/<sid>` | 会话总览与逐轮摘要（**第一步必读**，避免盲拉全文） |
| `/api/s/<sid>/turns/<n>` | 某一轮的全部调用摘要 |
| `/api/s/<sid>/calls?offset=&limit=&turn=` | 调用分页列表（不含正文） |
| `/api/s/<sid>/calls/<seq>` | 单次调用的 usage、缓存边界、输出段索引 |
| `/api/s/<sid>/calls/<seq>/context?offset=&limit=&state=` | 该次调用实际携带的上下文块清单 |
| `/api/s/<sid>/blocks/<idx>?offset=&limit=&full=1` | 上下文块原文（大块请用 `offset`/`limit` 分页，别盲传 `full=1`） |
| `/api/s/<sid>/blocks/<idx>/find?q=&offset=&limit=` | 单块内全部命中位置与所在分片 |
| `/api/s/<sid>/blocks/<idx>/users?offset=&limit=` | 反查该块被哪些调用带过 |
| `/api/s/<sid>/outputs/<seq>?seg=&offset=&limit=` | 模型/工具输出全文（按段与分片读） |
| `/api/s/<sid>/compact` | 压缩事件：真实 `pin`/`hit`/`credit` 与修正前后可见字数对照 |
| `/api/s/<sid>/trend?g=&offset=&limit=` | 逐调用上下文演化与相邻增量 delta |

### 工具、聚合、排行与导出
| 端点 | 用途 |
| --- | --- |
| `/api/tools?sid=&src=&view=&tool=&offset=&limit=&refresh=` | 按工具或 Shell 程序（`view=progs`）聚合调用与开销，带 `tool=` 可下钻 |
| `/api/stats?src=&ws=&from=&to=` | 跨会话汇总统计（`meta.units` 声明量纲） |
| `/api/analytics/aggregate?by=&from=&to=&model=&ws=&tool=&src=&sid=&is_sub=&billed_only=&offset=&limit=&refresh=` | **服务端分组聚合**（`by` 任选 `day`/`week`/`hour`/`model`/`ws`/`tool`/`src`/`is_sub` 组合） |
| `/api/analytics/calls?from=&to=&model=&ws=&tool=&src=&sid=&fields=&sort=&order=&format=&offset=&limit=&refresh=` | 逐调用宽表（`fields=` 投影、`sort=` 排序、`limit<=500`；`format=csv\|jsonl` 流式导出上限 `100000` 行） |
| `/api/rank?what=block\|call&sort=&order=&k=&from=&to=&cx=&src=&offset=&limit=&refresh=` | 逐块 / 逐调用排行（`cx=1` 纳入压缩摘要，默认排除） |
| `/api/schema` | 机器可读字段字典：列类型、单位、可空性与端点清单 |

## 3. 常用查询示例

```bash
# 1) 跨会话接续：先搜定位，再读摘要和关键轮次
curl --noproxy '*' -sS "${AUTH[@]}" "$BASE/api/search?q=checkout&src=codex&limit=10"
curl --noproxy '*' -sS "${AUTH[@]}" "$BASE/api/s/<sid>"
curl --noproxy '*' -sS "${AUTH[@]}" "$BASE/api/s/<sid>/turns/<n>"

# 2) 压缩后找回原文：按关键词搜原始块，再分片读
curl --noproxy '*' -sS "${AUTH[@]}" "$BASE/api/find?q=<关键词>&sid=<sid>&limit=10"
curl --noproxy '*' -sS "${AUTH[@]}" "$BASE/api/s/<sid>/blocks/<idx>?offset=0&limit=4000"

# 3) 审计工具 / 插件开销：先看工具聚合，再按天×模型聚合
curl --noproxy '*' -sS "${AUTH[@]}" "$BASE/api/tools?limit=30"
curl --noproxy '*' -sS "${AUTH[@]}" "$BASE/api/analytics/aggregate?by=day,model&from=2026-12-01"

# 4) 宽表抽样前先看 schema 确认字段与单位
curl --noproxy '*' -sS "${AUTH[@]}" "$BASE/api/schema"
curl --noproxy '*' -sS "${AUTH[@]}" "$BASE/api/analytics/calls?fields=ts,model,pin,hit,credit,cost&sort=cost&order=desc&limit=20"
```

## 4. 口径与硬约束

- **统一信封**：JSON 接口返回 `{ok, data, meta}`；分页以 `offset` / `limit` 和 `meta.has_more` / `meta.next` 为准，别假设一次拉完。
- **时间量纲**：`/api/sessions` 的 `mtime` 是**秒**；宽表 `ts` 以 `meta.ts_unit` / `/api/schema` 为准；`from` / `to` 为服务器本地时区 `YYYY-MM-DD`。
- **费用口径**：`credit` 是 WorkBuddy 真实扣费积分，`cost` 是按价目表估算的人民币成本——**不要混加或混用**；涉及 `billed_only` 等筛选口径先读 `meta`。
- **性能纪律**：`refresh=1` 会触发重扫，只在结果明显陈旧时用一次，翻页不要重复带；宽表与聚合能服务端算（`/api/analytics/aggregate`）就不要拉全表自己算；不要为查一个问题把整份会话原文塞进上下文。
- **严格只读**：只用 `GET`；**不要调用** `POST /shutdown` 或隐私设置接口；**不要**直接 `grep` `~/.workbuddy` 等原始 jsonl/sqlite 替代 API（隐私屏蔽、压缩修正、去重与计费口径都在服务端完成）。
- **不污染仓库**：跨会话接续或评审结论直接留在对话里，不要为了交接往用户仓库新建 `.md`；只做查询时不要修改 token-trace 源码，也不要重启或停止用户正在用的实例。
