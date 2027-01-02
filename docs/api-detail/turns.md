# 轮次状态

[API 总表](../API.md) · [命令行等待与退出码](../USAGE.md#轮次等待) · [核对一次接力](../guide/relay.md)

`GET /api/s/<sid>/turn-status` 在 v2.3.1 中提供。每次请求重新核对可见性并立即返回快照。要持续守候，优先用 `tt wait`，它会处理退避、超时和续等。

<a id="固定要观察的一轮"></a>

## 目标轮次

| 参数 | 用法 |
| --- | --- |
| 无 | 查询最近一轮，取得 `meta.anchor` 和 `meta.cursor` |
| `turn` | 传入之前的 `meta.anchor` 固定同一轮。不要传消息块号或 `data.turn_id` |
| `after` | 传入开始观察时的 `meta.cursor`。返回之后新出现的第一轮，尚未出现时为 `waiting`。此时保留原游标，选中后改用 `turn` |
| `reply=1` | 明确终态时请求 `data.final_reply`，最多 4000 字符 |
| `reply=1&candidate=1` | 允许读取未确认结束的候选答复 `data.candidate_reply`。该请求不能证明静默持续时长 |

`turn` 和 `after` 互斥，必须使用同一 SID 的原始值。重复参数、格式错误返回 400，隐藏或不存在的会话返回 404。一次工作可能包含多次调用和进度消息，与页面按用户块划分的轮号未必相同。目标丢失时不能用新答复补位。

<a id="判断结果"></a>

## 状态与证据

下面是虚构的终态响应节选。轮次已结束，检查仍有失败项。

```json
{
  "ok": true,
  "data": {
    "sid": "codex-example", "turn_id": "turn-7", "status": "completed",
    "basis": "task_complete", "reason": null,
    "ended_at": "2026-12-27T00:12:29.000+08:00",
    "observed_at": "2026-12-27T00:12:31.200+08:00",
    "refs": [7, 12], "reply_idx": 12, "truncated": false,
    "final_reply": "检查已结束，仍有一项未通过。"
  },
  "meta": {"time_basis": "completed_at", "reply_pending": false}
}
```

| 读取 | 含义 |
| --- | --- |
| `data.status` | `waiting` 还没有新轮次。`running` 已有起点、未见终态，无法说明进程是否存活。`completed`、`failed`、`aborted` 是终态。`unknown` 表示证据不足 |
| `basis`、`reason` | 来源事件或候选依据、无法确认的原因。任务是否通过仍要查工具结果 |
| `refs`、`reply_idx` | 原文块号、答复块号，0 有效。只有终态事件时答复及块号可为 `null`。`truncated=true` 时按块查全文 |
| `ended_at` | 优先取来源完成时间，其次取终态事件时间，分别对应 `meta.time_basis` 的 `completed_at`、`event`。两者都缺时返回 `null` |
| `observed_at`、`last_activity_at` | 服务观察时间、最近可定位的活动时间。时间为带时区的 ISO 8601 |
| `meta.activity`、`idle_eligible` | 同一目标有无变化、能否开始观察静默。`idle` 和 `timeout` 由等待端判断 |
| `meta.retryable`、`reply_pending` | 快照可能仍在写入、终态对应的公开正文未确认。CLI 会短暂复核缺失正文 |

- Codex 关联 [原生轮次事件](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/protocol.rs#L2348-L2378)与[正式消息阶段](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/models.rs#L994-L1004)。仅有进度、单次调用或可恢复错误不触发完成。同一 SID 的多个文件按原生轮次合并，压缩不单独拆轮。DeepSeek Harness 按[原生 turn/end 原因](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/core/session/src/types.ts#L202-L231)区分完成、错误、中断和未知。旧记录若只含消息则无法还原强终态。OpenCode 按原生 `idle` 消息的 `outcome`（`succeeded` / `failed` / `interrupted`）输出终态（`basis=idle_<outcome>`）。
- WorkBuddy 5.12.3 起写入 `acp-terminal-state`，`basis=acp_<stopReason>` 是原生终态。更早记录没有该事件：仅当该轮最后一条助手块 `status=completed`、带 `message.usage`，且其后到下一轮开始前没有任何工具块时，才返回 `completed` 与 `basis=inferred_final_reply`；`handoff` 中对应 `context.status.hint=inferred`。这只是弱推断，不能区分正常结束与进程随后退出，其余旧轮次仍按 `unknown` 处理。ZCode、Antigravity 的助手消息最多作为静默候选。已知待决工具、审批、子代理或不完整快照阻止静默判定。完成回复不代表代码检查通过。请按当前授权另查 `handoff` 和原始回执。

## 跨分片核查与续等

Codex 的 [SessionMeta](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/protocol.rs#L3418-L3420) 同时含 `session_id` 和 `id` 时，前者标识根线程，后者标识具体线程。旧记录沿用唯一的 SID。服务核对工作区、父会话、文件签名，再按轮次 ID、开始时间和片内顺序合并目标线程的事件。压缩不单独拆轮，普通详情、块号和用量统计不变。

- `meta.parts` 是候选文件数，`meta.thread_parts` 是目标线程的文件数。两者为 27 和 1 时，可能有 26 份子线程记录，不能据此统计压缩次数。
- `refs` 和 `reply_idx` 只引用主详情。答复只在其他片时 `reply_idx=null`，用 `reply_ref.turn` 重新请求 `turn-status?turn=定位值&reply=1`。`reply_ref.part` 从 1 起，仅本次快照有效。`idx` 从 0 起，片内块号不能传给主详情的 `/blocks`。

| `reason` | 怎样处理 |
| --- | --- |
| `pending_start` | 尾部有未配对事件，返回 `unknown`、`retryable=true` 和已核实的 `meta.cursor`，不附上轮答复。`after` 可等新起点，`turn` 仍只认原轮次。`meta.part_issue=unbound_user` 时 CLI 默认继续等，`unbound_end` 或 `incomplete_event` 时默认返回未知 |
| `unverified_parts` | 文件归属不明。`meta.part_issue` 可为 `membership`、`session`、`workspace`、`parent` 或 `target_missing`。`--next` 也不猜起点。旧服务可能只报 `multiple_parts` |
| `ambiguous_turn`、`history_changed` | 证据或顺序冲突、原目标消失，停止并核实历史 |
| `unstable_snapshot` | 读取期间变化或有残行。仅当文件增长、无残行且边界可核对时 `meta.growing=true`，按退避间隔等至总时限。其余情形只做有限重试。不稳定快照不能确认终态，多分片不作静默推断 |

## CLI 与 MCP 游标

HTTP 只接收裸 `after` 和 `turn`，下列游标供等待客户端原样续传。CLI 结果另含 `data.already_finished`、`meta.elapsed_seconds` 和 `meta.polls`。

- `tt wait` 的 `meta.wait_cursor` 采用 `after:` 或 `turn:` 前缀。前者记录尚未出现新轮次时的原始起点，后者表示已选定轮次。续等用 `--cursor` 原样传回，不能与 `--next` 同用。游标不授权访问，重新校验权限和历史，不继承上次连接的静默时长。HTTP 调用方仍使用本节原有的无前缀字段 `after` 和 `turn`。
- CLI 和 MCP 返回 `completed`、`failed` 或 `aborted` 且目标起点有效时，`meta.next_cursor` 取值为 `after:` 加本次目标的定位值。需要连续观察时用它接收之后的第一轮。即使此时还有更新的轮次，也不会跳到历史末尾。`unknown` 和 `idle` 不推进边界。超时仍使用 `meta.wait_cursor`。重复使用同一游标可能再次读到同一轮，接收方按 SID 和 `turn_id` 去重。
- [`tt relay`](../guide/relay.md) 是基于本节接口的本地 CLI，没有新增 HTTP 端点或 MCP 工具。`new --json` 只返回 `nonce`。`arm` 和 `verify` 的 JSON 直接使用顶层字段 `status` 及对应的 `wait_cursor`、`next_cursor` 或 `review_cursor`，不返回答复正文。`review_cursor` 可作为 `tt wait --cursor` 的参数复核首轮，不代表验收通过。
