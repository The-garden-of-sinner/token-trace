# Token Trace JSON API

[使用手册](USAGE.md) · [会话与工具](api-detail/sessions.md) · [轮次状态](api-detail/turns.md) · [用量分析](api-detail/analytics.md) · [MCP](guide/integrations.md#只读-mcp)

<a id="2-快速开始"></a>

<a id="第一个请求"></a>

## 请求示例

[启动本机服务](INSTALL.md)后，先确认服务身份，再取最近修改的三个公开会话。以下示例使用默认端口，未设置访问令牌。

```bash
BASE=http://127.0.0.1:8765
curl --noproxy '*' -i "$BASE/api/health"
curl --noproxy '*' "$BASE/api/sessions?sort=latest&fields=id,src,mtime&limit=3"
```

- 端口取 `TRACE_PORT`。探活应返回 200 且响应头含 `Server: TokenTrace/`。设置了 `TRACE_TOKEN` 时，每个请求都要加 `Authorization: Bearer <令牌>`。不要在 URL 里放令牌。
- 将返回的 `data[].id` 原样填入下表的 `<sid>`，保留平台前缀。例子中的 `<idx>` 是从 0 起的块号，`<seq>` 是从 1 起的调用号。
- 本文对应 **v2.3.2**（含本轮开发更新），共 35 个 JSON 端点。v2.3.2 发布时为 34 个，v2.3.1 发布时为 31 个，v2.3.0 有 30 个（缺少 `turn-status`）。在本机打开 `/api`，或读 `/api/schema` 的 `data.endpoints[].route` 确认版本支持，比较路径前去掉查询串。

<a id="3-统一约定"></a><a id="时间戳量纲易错点"></a>

## 返回格式

使用 UTF-8。JSON 请求成功时读取 `data` 和 `meta`，失败时检查 HTTP 状态码与 `{"ok":false,"error":"..."}`。常见的 400 表示参数有误。隐藏和不存在的会话均返回 404。数据接口只读，结果可能含原文，请只向获授权的客户端提供。

分页端点一般接受 `offset` 和 `limit`，有 `meta.next` 时按相对 URL 继续。交接候选、时间线和轮次各有自己的续读位置。日期按服务本地自然日，起止都包含。会话修改时间 `mtime` 是 Unix **秒**，首条记录 `first_ts` 和调用 `ts` 是**毫秒**。按天统计调用请用 [`analytics/calls` 的 `date`](api-detail/analytics.md#逐调用宽表)。

## 会话与原文

[筛选与刷新](api-detail/sessions.md#会话筛选) · [检索范围](api-detail/sessions.md#检索与刷新) · [增量读取](api-detail/sessions.md#接续与增量读取)

| 请求 | 用途 |
| --- | --- |
| `GET /api/health` | 服务版本、进程、索引就绪状态和缓存 |
| `GET /api/schema` | 运行中服务的端点、字段类型和单位 |
| `GET /api/sessions` | 按工作区、来源和日期列会话，`fields` 选列 |
| `GET /api/search` | 按关键词查片段，`group=session` 按会话分组 |
| `GET /api/find` | 同一块的命中合并，保留位置和跳转链接 |
| `GET /api/s/<sid>` | 会话统计、每轮摘要和冷启动调用号 |
| `GET /api/s/<sid>/turns/<n>` | 一轮的调用和可定位的起止范围 |
| `GET /api/s/<sid>/calls` | 调用清单，`after_seq` 续读 |
| `GET /api/s/<sid>/calls/<seq>` | 单次用量、缓存边界、块数和输出段索引 |
| `GET /api/s/<sid>/calls/<seq>/context` | 上下文块清单，可按 `state` 筛选 |
| `GET /api/s/<sid>/blocks` | 按 `idxs=` 批量读取 1..50 个块原文，支持 `decode=1` |
| `GET /api/s/<sid>/blocks/<idx>` | 块原文，按字符分页、`full=1` 取全文或 `decode=1` 解参数 |
| `GET /api/s/<sid>/blocks/<idx>/find` | 块内命中位置和分片 |
| `GET /api/s/<sid>/blocks/<idx>/users` | 哪些调用携带过该块 |
| `GET /api/s/<sid>/blocks/<idx>/images` | 按需读取 Codex 主分片块内嵌图片元信息；`raw=1&i=0` 返回第 `i` 张位图二进制 |
| `GET /api/s/<sid>/outputs/<seq>` | 输出原文，`seg` 指定段 |

<a id="按证据交接"></a><a id="轮次状态"></a><a id="跨分片核查与续等"></a>
<a id="workbuddy-执行证据"></a><a id="codex-异步执行"></a>

## Agent 查询

[交接依据](api-detail/sessions.md#按证据交接) · [工具执行与后台任务](api-detail/sessions.md#工具执行) · [轮次状态与跨分片核查](api-detail/turns.md)

| 请求 | 用途 |
| --- | --- |
| `GET /api/s/<sid>/brief` | 按字符预算摘录需求、回答和操作 |
| `GET /api/s/<sid>/timeline` | 读附近消息或 `after_idx` 之后的新增块 |
| `GET /api/actions` | 按文件、工具或命令关联请求和结果 |
| `GET /api/handoff` | 用 `ws` 和 `ws_mode=here` 找候选，唯一匹配时给交接单；`preview=0` 仅读索引 |
| `GET /api/s/<sid>/handoff` | 列出已完成、曾失败和待验证的记录，附原文块号 |
| `GET /api/audit` | 按工作区或日期范围批量核验助手最近一轮的完成声明 |
| `GET /api/s/<sid>/audit` | 抽取单会话最近一轮的完成声明并标注 `verified` / `unverified` / `contradicted` / `stale` |
| `GET /api/s/<sid>/turn-status` | 单次状态快照，持续等待用 [`tt wait`](USAGE.md#轮次等待) |
| `GET /api/s/<sid>/tree` | 父子会话、关联依据和公开后代用量 |

<a id="开销核查优先级"></a><a id="用量前后对照"></a>

## 用量与诊断

[开销线索](api-detail/sessions.md#开销核查优先级) · [前后对照](api-detail/sessions.md#用量前后对照) · [诊断](api-detail/sessions.md#会话诊断) · [分析字段与取数示例](api-detail/analytics.md)

| 请求 | 用途 |
| --- | --- |
| `GET /api/tools` | 按工具汇总，`view=carry` 看结果累计携带量 |
| `GET /api/waste` | 定位重复操作、大返回和压缩后重读，`view=priority` 按块合并，支持 `reason` 筛选与汇总 |
| `GET /api/compare` | 默认覆盖两期全部匹配会话，比较等长日期区间的调用、输入和重试 |
| `GET /api/s/<sid>/diagnose` | 缓存骤降和数据质量，`detail=1` 加载全文诊断 |
| `GET /api/s/<sid>/trend` | 逐调用的上下文组成、命中率与变化量 |
| `GET /api/s/<sid>/compact` | 压缩事件、可见字数及一致性 |
| `GET /api/stats` | 跨会话统计，按会话筛选 |
| `GET /api/analytics/calls` | 逐调用宽表，18 列，含 `is_sub` 和 `root`，可导出 CSV 或 JSONL |
| `GET /api/analytics/aggregate` | 按调用日、模型、工作区等分组，`meta.totals` 给全量合计 |
| `GET /api/rank` | 逐块或逐调用排行，支持分页导出 |

<a id="mcp-stdio-协议"></a><a id="10-变更记录"></a>

[MCP stdio 协议](guide/integrations.md#mcp-stdio-协议) · [版本记录](RELEASE.md) · [历史 API 变更明细](https://github.com/The-garden-of-sinner/token-trace/blob/1fab86d2cdcae4f38e435269d4d8aa00704376d7/docs/API.md#10-变更记录) · [索引与缓存实测](reference/benchmarks.md#索引与缓存的取舍)
