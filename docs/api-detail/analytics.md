# 用量分析 API

[API 入口](../API.md) · [使用手册](../USAGE.md)

[分组聚合](#分组聚合)的 `meta.totals` 提供指定日期的用量合计。[排行导出](#排行导出)按调用或上下文块列出主要开销，使用 `sid` 与 `seq` 或 `idx` 回查原文。

## 逐调用宽表

`GET /api/analytics/calls` 每次模型调用一行。示例选取输入 token 最多的 5 次调用，仅返回定位和对账字段。

```http
GET /api/analytics/calls?sort=pin&limit=5&fields=sid,seq,model,tool,pin,hit,pout
```

**宽表和聚合共用的筛选条件**可以叠加，省略时不限范围。

| 参数 | 匹配规则 |
| --- | --- |
| `from`、`to` | 按调用 `ts` 筛选，含两端。`YYYY-MM-DD` 用服务端本地日期，`to` 包含整天。也可传 Unix 时间戳，`0 < n < 10^14`，大于 `10^11` 按毫秒，其余按秒 |
| `model` | 归一后精确匹配。转小写，把连续的空格、下划线和连字符折叠为一个 `-` |
| `ws`、`tool` | 工作区路径、工具名，均按子串匹配，忽略大小写 |
| `src` | 平台名精确匹配，取 `workbuddy`、`zcode`、`codex`、`dsh`、`antigravity` 或 `opencode` |
| `sid` | 会话 ID 精确匹配。宽表查不到时返回空数组，命中隐私规则时返回 404 |
| `exclude_sid` | 逗号分隔的排除会话列表（完整 SID 或裸 UUID）；显式传入时在 `meta.excluded_sids` 回显实际排除的公开会话 ID |
| `refresh` | `1` 强制重扫索引，聚合跳过读缓存。翻页时省略 |

**宽表参数**

| 参数 | 默认值 | 用法 |
| --- | --- | --- |
| `fields` | 全部列 | 逗号分隔，保留给定顺序并去重 |
| `sort` | 原顺序 | 可按任一列排序，包括没选入 `fields` 的列。同值保持原顺序，`null` 始终排最后 |
| `order` | `desc` | 也可选 `asc`，须同时传 `sort` |
| `format` | `json` | 可选 `csv`、`jsonl` 流式导出 |
| `offset`、`limit` | `0`、`200` | JSON 每页最多 500 行。导出默认和上限均为 100000 行 |

日期非法、起点晚于终点，或列名、排序、格式参数错误，都返回 HTTP 400 和 JSON 错误信息。
JSON 的 `meta.total` 是筛选后总行数，`meta.row_count` 是本页行数。按 `meta.next` 继续，末页省略该字段。

**字段字典**共 18 列，含以下定位信息和用量指标。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `sid`、`ws`、`src` | str | 会话 ID、工作区路径、来源平台 |
| `seq`、`turn` | int | 会话内调用序号（从 1 起）、所属轮次 |
| `ts`、`date` | int、str | Unix 毫秒、服务端本地日期。时间异常时分别为 `0`、`""` |
| `model`、`tool` | str | 模型展示名（未知时为空串）、工具名（含 `最终回答`） |
| `pin`、`hit`、`miss`、`pout` | int | 输入、缓存命中、未命中、输出 token。`miss = pin - hit` |
| `rate` | float 或 null | 缓存命中率 `hit / pin`，范围 0–1。输入为零时为 `null` |
| `credit`、`cost` | float | WorkBuddy 实际积分、按各平台模型刊例价估算的金额（人民币元） |
| `is_sub`、`root` | bool、str | 是否子代理、父会话的 `rootRequestId` 线索（主会话为空串） |

**流式导出**按 `fields` 选列，分块发送附件 `token-trace-calls-<时间>.csv` 或 `.jsonl`。

```http
GET /api/analytics/calls?format=csv&fields=date,model,pin,hit,pout&limit=1000
```

- CSV 使用 UTF-8 BOM、表头和 `\n` 换行，空值留空，布尔值写 `true` 或 `false`。文本以制表符、回车开头，或忽略前导空白后以 `= + - @` 中的字符开头时，前置单引号防止表格软件执行公式。
- JSONL 使用 `application/x-ndjson`，每行一个 JSON 对象，适合保留原始值和类型。
- 响应头 `X-Total-Count`、`X-Export-Count`、`X-Export-Max` 分别给出总行数、本批行数、单批上限。`X-Export-Truncated: true` 表示后面还有数据，把 `offset` 加上本批行数继续取。

## 分组聚合

`GET /api/analytics/aggregate` 按指定维度聚合调用。示例按模型汇总单日用量，起止日期相同。

```http
GET /api/analytics/aggregate?by=model&from=2026-12-26&to=2026-12-26
```

除[共用筛选条件](#逐调用宽表)外，还可以传以下参数。

| 参数 | 默认值 | 用法 |
| --- | --- | --- |
| `by` | `day,model` | 任选 `day`、`week`、`hour`、`model`、`ws`、`tool`、`src`、`is_sub`，逗号分隔。空维度、重复或未知维度返回 400 |
| `include_children` | `0` | `1` 合并可见子代理，须指定 `sid`。`meta.scope.inferred_edges` 记录按时间窗口推断的关系数 |
| `is_sub` | `any` | `1` 只取子代理，`0` 只取主会话 |
| `billed_only` | `0` | `1` 只保留 `credit > 0` 或 `cost > 0` 的调用 |
| `offset`、`limit` | `0`、`200` | 按组分页，每页最多 1000 组 |

三个开关也接受 `true/false`、`yes/no`，留空或 `any` 使用默认值。非法开关或缺少必需的 `sid` 返回 400。
结果按 `by` 各列依次升序排列。`day` 为本地日期，`week` 为该周周一日期，`hour` 为 `YYYY-MM-DD HH:00`。

每行含分组键和下列指标。**`meta.totals` 始终覆盖筛选后的所有调用**，只求总量可传 `limit=1`。

- `calls` 为调用数。`pin`、`hit`、`miss`、`pout`、`credit`、`cost` 为各列合计，积分和金额保留 6 位小数。
- `unpriced` 为模型缺少定价的调用数。这些调用的 `cost` 按 0 计，不能据此判定免费。
- `rate = hit / pin`，`avg_pin = pin / calls`。两者均用合计值计算，分母为零时返回 `null`。

翻页看 `meta.has_more`，为真时把 `offset` 加上本页组数。`truncated` 只说明本页组数小于 `total_groups`，末页也可能为真。
`meta.scope` 回显筛选条件。`fallback_sessions` 统计因缺少索引列而回退到全文解析的会话，有回退时 `degraded=true`。

## 排行导出

`GET /api/rank` 与网页 `/rank` 使用同一排行。默认 `what=block&sort=token&order=desc`。按 `product` 排序可定位累计携带量最大的工具结果。

```http
GET /api/rank?what=block&sort=product&k=tool_result&limit=5
```

| `what` | `sort` 可选值 | `k` 可选值，逗号分隔取并集 |
| --- | --- | --- |
| `block` | `token` 估算长度、`count` 携带次数、`product` 两者乘积 | `tool_result`、`injected`、`user`、`tool_call`、`assistant` |
| `call` | `token` 输入加输出、`in` 输入、`out` 输出 | 取调用排行返回的 `model_key` 归一键 |

- `from`、`to` 只收 `YYYY-MM-DD`，按块写入日或调用日筛选，含两端。`src` 精确匹配平台。块排行默认排除压缩摘要，传 `cx=1` 纳入。
- `order=asc` 将零值行移到末尾，移入行数见 `meta.zero_rows`。非法排行类型、排序、`k`、日期范围或 `cx`（仅 `0/1`）返回 400。
- 默认 `offset=0&limit=100`，上限 500 行。`refresh=1` 重扫索引，后续页用 `meta.next`。首次排序仍要处理全库。
- 两种行都有 `rank`（筛选后从 1 起）、`sid`、`title`、`src`、`ts`、`day`、`metric`（排序值）、`share`。`share` 等于 `metric / meta.totals.max_metric`，表示相对最高值的比例，最大值为零时分母取 1。

| 类型 | 其余行字段 | `meta.totals` 中除 `max_metric` 外的合计 |
| --- | --- | --- |
| 块 | `idx`（块号）、`kind`、`label`、`est`（估算 token）、`users`（携带次数）、`product = est × users` | `blocks`、`archived_tokens`（估算长度之和）、`carried_tokens`（乘积之和）、`carried`（携带次数之和） |
| 调用 | `seq`、`model`、`model_key`、`tool`、`turn`、`pin`、`pout`、`total = pin + pout` | `calls`、`tokens`、`pin`、`pout` |

## 字段元数据

`GET /api/schema` 的 `data` 给出 `api_version`、`ts_unit`、`date_tz` 和 `endpoints`（每项含 `route`、`doc`）。按 `data.fields` 下的路径查字段。

| 路径 | 内容 |
| --- | --- |
| `analytics_calls` | `columns` 逐列给出 `type`、`unit`、`nullable`、`desc`，另有 `sortable` 和 `filterable` |
| `analytics_aggregate` | `dimensions` 维度类型与格式、`metrics` 指标类型与单位及可空性、`filterable` |
| `rank.block.row`、`rank.call.row` | 两种排行行字段的类型、单位、可空性和说明 |
| `stats.units` | 会话统计字段的单位 |

## 会话统计

`GET /api/stats` 按 `src` 和完整工作区路径 `ws` 精确匹配，也支持 `exclude_sid` 排除指定会话（显式传入时回显 `meta.excluded_sids`）。`from`、`to` 只收本地日期 `YYYY-MM-DD`，范围非法返回 400。
接口按**会话修改日**筛选整段会话。跨两天的会话若在第二天结束，查询第二天会计入两天的调用。仅统计当天调用时使用[分组聚合](#分组聚合)。

`meta.scope.session_filters` 回显条件，`time_field` 指向会话 `mtime`，`call_time_filtered=false`。
`meta.units` 用路径标明量纲，例如 `cold[].ts` 是 Unix 毫秒，`tools.*.cost` 是元，`costly_blocks[].cost` 是估算 token 数乘以携带次数。

- `cost` 为刊例价估算，拆作 `cost_fresh`（未命中输入）、`cost_cache`（缓存读取）和 `cost_out`（输出）。`tools` 按归一工具名汇总调用数、用量、未命中输入 `fresh = pin - hit` 和成本。
- `costly_blocks` 最多列 20 条，`carry_tokens` 与该行的 `cost` 都是 `est × users`。`usage_uses` 和 `usage_carry_tokens` 只计 `pin > 0` 的调用。用 `sid` 和 `idx` 回查原文及携带该块的 [调用清单](../API.md#会话与原文)。

## 取数示例

先按 [API 入口](../API.md) 确认本机服务和端口。下例只用 Python 标准库，逐页累加输入与命中量，适用于无令牌或 ASCII 令牌的本机服务。

```python
import http.client
import json
import os
from contextlib import closing

port = int(os.getenv("TRACE_PORT", "8765"))
token = os.getenv("TRACE_TOKEN", "")
headers = {"Authorization": "Bearer " + token} if token else {}
path = "/api/analytics/calls?fields=pin,hit&limit=500"
pin = hit = 0
while path:
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=60)) as conn:
        conn.request("GET", path, headers=headers)
        res = conn.getresponse()
        if res.status != 200 or not res.getheader("Server", "").startswith("TokenTrace/"):
            raise RuntimeError(f"检查本机服务和授权，HTTP {res.status}")
        page = json.load(res)
    for row in page["data"]:
        pin += row["pin"]
        hit += row["hit"]
    path = page["meta"].get("next")
print("输入", pin, "命中率", hit / pin if pin else None)
```

## 统计口径

- **公开 API 排除隐私会话**。用 `/stats?public=1` 对照会话统计，用 `/?public=1&time_by=mtime` 对照首页选中的会话。首页默认按调用日筛选，详见[首页范围与对账](../reference/data.md#首页范围与对账)。
- **宽表可能含最终回答和缺少独立用量的调用**。`/api/sessions` 的 `calls` 来自会话索引，求和可能与宽表 `meta.total` 不同。`pin=0` 时会话列表的 `rate` 为 0，宽表和聚合返回 `null`。
- **活跃会话可能在翻页时继续写入**，对账时尽量用一次聚合请求。宽表、聚合、排行的 `meta.indexed_at` 和 `source_mtime_max` 分别为索引时间、最新源文件修改时间（Unix 秒）。`data_as_of` 是后者的本地时间，`refreshed` 标记是否强制刷新。
