---
name: token-trace
description: 通过本机 token-trace（简称 `tt`）只读 JSON API 回溯 WorkBuddy / Codex / ZCode / DSH / Antigravity 会话：跨会话接续、跨 Agent 评审意见读取、上下文压缩后找回原文、逐调用 token / 积分 / 成本与缓存命中查询。用户提到 token-trace、`tt`、8765、查会话用量或成本、让 Agent 读一下某平台做的 XXX 并接着改时使用。
---

# Token 轨迹（token-trace，简称 `tt`）

把本机会话记录还原成逐次调用的轨迹，供 Agent 按需读取，代替把整段历史复制进提示词或往仓库写
review / 交接文档。用户说「用 `tt` 读一下…」即指本工具。**先确认服务可达，再取数**；全程只读本机 `127.0.0.1`。

## 接入：先探活，不要假设 8765 已在运行

1. **端口与令牌**：`PORT="${TRACE_PORT:-8765}"`，`BASE="http://127.0.0.1:$PORT"`；`TRACE_TOKEN`
   非空时每个请求加 `Authorization: Bearer $TRACE_TOKEN`。本机请求必须绕代理：curl 加
   `--noproxy '*'`（Python 用 `http.client` 或 `ProxyHandler({})`）。
2. **探活**（唯一可信的「已在运行」判据）：
   ```bash
   curl --noproxy '*' -sS -D - -o /dev/null "$BASE/api/health"
   ```
   要求 HTTP **200** 且响应头 **`Server: TokenTrace/...`**；只看 200 会把占用端口的其它程序
   误认成 token-trace。设了令牌就加 `-H "Authorization: Bearer $TRACE_TOKEN"`。
3. **没在运行再启动**（无头、幂等，不弹浏览器）：
   - Linux 源码：`TRACE_NO_BROWSER=1 ./start.sh`（先看状态用 `./start.sh status`，退出码 0=运行中）
   - Linux deb 安装：`TRACE_NO_BROWSER=1 token-trace`（状态用 `token-trace status`）
   - Windows 源码：`.\windows\start.ps1 start -NoBrowser`（状态用 `.\windows\start.ps1 status`）
   - Windows 单文件：`.\TokenTrace.bat start` 无头拉起（`.\TokenTrace.bat status` 查看，退出码 0=运行中）。
   `start.sh` / `token-trace` 发现源码更新时会重启已有实例；只做查询时别改 token-trace 源码。
4. **仍不通就停下向用户报告**：可能是端口被其它程序占用或 `TRACE_TOKEN` 不符。**不要擅自换端口
   另起实例**（会重复扫描，并与既有实例共用隐私配置且状态分叉）。
5. 服务无访问默认 10 小时后自动停止（`TRACE_IDLE_TIMEOUT`）；每次新任务先重新探活。

## 只读口径与硬约束

- 只读接口一律 `GET`。写操作仅 `POST /shutdown` 与本机隐私设置表单——**不要调用**。
- **隐私模式**：相关会话 / 工作区在列表、搜索、聚合、排行中自动排除，按 ID 直接取返回 **404**。
  404 表示被隐私规则屏蔽，不是数据不存在；不要绕过、不要改用文件路径去读原文。
- 先定位再取原文：用 `/api/search` 或 `/api/find` 缩小范围，再读摘要 / 单轮 / 单块分片；别整包拉全会话进上下文。
- 分页用 `offset` / `limit` 或响应里的 `meta.next`；`limit` 有上限（宽表 500、CSV/JSONL 导出 100000），
  不要假设一次能取全。
- 时间：`/api/analytics/calls` 行的 `ts` 和 `/api/schema` 声明的量纲为准（`meta.ts_unit`）；
  `/api/sessions` 的 `mtime` 是秒；`from`/`to` 日期筛选用 `YYYY-MM-DD`（服务器本地时区）。
- 金额：`credit` 是积分，`cost` 是人民币估算；统计口径差异（如 `billed_only`）先看 `meta` 与 `/api/schema`。
- 统一信封 `{ok, data, meta}`；`ok:false` 或非 2xx 是错误，不要当空数据继续计算。
- `refresh=1` 会强制重扫，耗时高（宽表 / 聚合 / 排行等支持），只在不刷新就不对时用一次，
  翻页别反复带。
- 字段、参数、导出口径以服务自身 `GET /api/schema`、`GET /api` 及仓库 `docs/API.md` 为准
  （deb 安装版在 `/usr/share/token-trace/docs/API.md`）。

## 场景 → 端点

| 任务 | 接口 | 备注 |
| --- | --- | --- |
| 找某个任务的会话 | `/api/search?q=&src=&scope=&limit=` | 跨会话全文；`src` 可选 workbuddy / codex / zcode / dsh / antigravity |
| 保底按块精确检索 | `/api/find?q=&sid=&src=&from=&to=&limit=` | 按块匹配，定位原句 / 决策 / 报错 |
| 会话总览与逐轮摘要 | `/api/s/<sid>` | 先读摘要，再决定看哪轮哪次调用 |
| 某轮 / 某次调用 | `/api/s/<sid>/turns/<n>`、`/api/s/<sid>/calls/<seq>` | 调用详情含 usage 与缓存边界；不含全文 |
| 调用列表 / 分页 | `/api/s/<sid>/calls?offset=&limit=` | 不含正文，按 `seq` 继续读 |
| 块原文 | `/api/s/<sid>/blocks/<idx>?full=1` | 大块按 `offset` / `limit` 分页 |
| 输出全文 | `/api/s/<sid>/outputs/<seq>?seg=0` | 分片读，别一次拉很长输出 |
| 会话内找依据 | `/api/s/<sid>/blocks/<idx>/find?q=` | 单块内全部命中分片 |
| 压缩事件 | `/api/s/<sid>/compact` | 真实账单与修正前 / 后可见字数对照 |
| 会话清单 / 总览统计 | `/api/sessions`、`/api/stats`、`/api/s/<sid>/diagnose` | 诊断 `detail=0` 不解析全文，更省 |
| 逐调用宽表 | `/api/analytics/calls` | 可 `fields=` 投影、`sort=`、`format=csv|jsonl` 导出 |
| 服务端分组聚合 | `/api/analytics/aggregate?by=` | `by=day,model` / `ws` / `tool` 等，别拉全表自己算 |
| 排行 | `/api/rank?what=block|call` | `k=` 种类筛选、`from`/`to` 日期、`cx=1` 纳入压缩摘要 |
| 字段与端点总表 | `/api/schema`、`/api` | 实时清单以服务自身为准 |

## 典型流程

1. **跨会话接续 / 跨 Agent 评审**：`/api/search` 或 `/api/find` 定位 → `/api/s/<sid>` 看摘要 →
   `/api/s/<sid>/turns/<n>` / `/api/s/<sid>/calls/<seq>` / 块原文取关键结论与文件 → 再动手改代码。
   评审结论留在会话里即可，不要为了交接往仓库新增 `.md`。
2. **压缩后找回原文**：在会话内 `/api/find?q=<关键实现或决策词>&sid=<sid>` 找原始块；
   需要确认哪些内容被压缩替换时看 `/api/s/<sid>/compact`。
3. **查用量 / 成本**：`/api/analytics/aggregate?by=day,model` 或 `/api/analytics/calls?limit=...&fields=...`；
   先读 `GET /api/schema` 确认字段与单位，不要把 `credit` 与 `cost` 混用。

## 不要做

- 不要直接用 `grep` 扫 `~/.workbuddy` 等原始 jsonl / sqlite 替代 API：隐私屏蔽、压缩修正与计费口径
  都在服务端统一处理。
- 不要为一个查询重启、停止或换端口另起服务；不要停止用户正在用的实例。
- 不要把隐私 404 当空结果，也不要向其它会话 / 外部服务转发会话原文；只在本机会话里按需读取。
