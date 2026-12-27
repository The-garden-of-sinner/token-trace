# Agent 接入与协作

[安装 Skill](#安装-skill) · [查工具结果](#看工具执行过程) · [接入 MCP](#什么情况下需要-mcp) · [跨平台接力](#发起等待和继续)

| 任务 | 入口 | 能拿到什么 |
| --- | --- | --- |
| 在不同 Agent 间找回记录 | `tt` CLI 或本机 HTTP API | 可见会话中的工具请求、返回、用户原文、调用与开销 |
| 只让一个 MCP 客户端查看选定会话 | `tt mcp --sid SID` | 一份交接单和高优先级开销线索，可选短等待 |
| 等一轮任务结束 | `tt wait SID --reply --json` | 已核实的轮次、状态、时间和可用的正式答复 |
| 发起、排队、继续会话 | 对应平台的原生客户端 | 平台受理结果。实际执行、完成和验证还需分别核对 |

`handoff` 与默认 MCP 工具从 v2.3.0 提供。下文的 `wait`、`relay` 和 MCP 等待工具需要 v2.3.1 开发版。

## 安装 Skill

如需让 Agent 自己查证记录，把 [`SKILL.md`](../skills/token-trace/SKILL.md) 保存到宿主的技能目录。它只需要这一个文件。先在同一环境运行 `tt --help`，确认宿主能找到命令。

- **已启动服务**　在「设置 → 导出 Agent 技能」下载，或访问本机 `/skill`。Windows 单文件包也内置了该文件。
- **源码或 deb**　复制 `skills/token-trace` 目录，或把它软链到宿主的技能目录。deb 中的位置为 `/usr/share/token-trace/skills/token-trace`。

宿主可自定义路径，以下是用户级目录示例。

| Agent | 用户级 skills 路径 |
| --- | --- |
| WorkBuddy | `~/.workbuddy/skills/token-trace/SKILL.md` |
| Codex | `~/.codex/skills/token-trace/SKILL.md` |
| DSH | `~/.dsh/skills/token-trace/SKILL.md` |
| Antigravity | `~/.gemini/antigravity/skills/token-trace/SKILL.md` |

可以先试一条只读任务。「用 tt 找出本项目上次失败的测试。列出当时执行的命令、返回和后来的复测结果，附原文块号。不要执行历史命令。」

## 看工具执行过程

例如换一个编程助手继续改订单服务。交接单里有一条本地测试通过记录，助手在读完 CI 日志后说失败来自旧代码。要核对这句话，可以先找到命令，再看当时的返回。

```bash
tt handoff --here
tt actions --sid SID --file lru.go --json
tt commands --sid SID --q "go test" --json
tt around SID 62 --before 1 --after 2
tt block SID 73
```

把 `SID` 和块号换成实际查询结果。没有本机记录时可用 `tt demo --block 73` 查[虚构练习](demo-handoff.html)。

| 层次 | 查什么 | 能下的结论 |
| --- | --- | --- |
| 工具调用 | `idx`、工具名、参数、关联文件 | 请求了什么操作 |
| 对应返回 | `result_idx`、`link_basis`、原始结果 | 是否有写入回执、差异或明确的错误 |
| 后台执行 | `execution.steps`、`final_idx` 和退出码 | 启动之后是否等到了确定的结束。编号冲突时保留待核实 |
| 再次执行 | `failed[].retry_refs` | 同一命令后来是否通过。另一次测试通过不消除原失败 |
| 远端结果 | CI 运行、实际提交与工作树 | 本地记录只能用于对照，远端结论需要相应的运行证据 |

只有助手最终回复时可能看不到这些差别。即使读取日志的进程正常退出，日志里仍可能是一轮失败的测试。部分平台不保存完整回执，缺失时不要补造。[字段与示例](API-SESSIONS.md#按证据交接)

## 什么情况下需要 MCP

宿主能执行 `tt` 时，查原文和长时间等待可直接用 CLI。若只打算给客户端看一个会话的摘要，在用户控制的 MCP 启动命令中固定 SID。

```json
{
  "mcpServers": {
    "token-trace": {
      "command": "tt",
      "args": ["mcp", "--sid", "完整的公开会话ID"]
    }
  }
}
```

示例适用于使用 `mcpServers` 配置的宿主。先试虚构样本时，将 `args` 换成 `["mcp", "--demo"]`。真实模式会查询本机服务。

| 工具 | 默认是否可用 | 返回范围 |
| --- | --- | --- |
| `tt_handoff` | 是 | 交接摘要、状态与证据编号 |
| `tt_priority` | 真实模式 | 当前会话最多 5 条开销线索 |
| `tt_wait` | 需显式加 `--with-wait` | 1–15 秒短等待，返回状态、时间和游标，不附带答复正文 |

真实接入前用 `tt handoff SID` 和 `tt waste --sid SID --priority --limit 5` 核对内容。客户端会得到文件名、会话 ID 和统计量，确认其记录、转发策略。此限制只约束本连接，宿主的其他权限不变。不要在共享配置里写令牌。

这个进程等待标准输入上的客户端消息，不接受普通查询的 `--json` 或 `--fresh`。若使用源码，将 `command` 换成 Python 解释器，将 `args` 换成 `["-B", "/absolute/path/to/core/cli.py", "mcp", "--demo"]`。演示只开放 `tt_handoff`，不启动本机服务。

### MCP stdio 协议

`tt mcp --sid SID` 或 `tt mcp --demo` 使用 [MCP 2025-11-25 的 stdio 传输](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)，采用 UTF-8 的逐行 JSON-RPC 2.0 消息。真实模式复用 [HTTP 查询](API.md)，不新增监听端口。

客户端先发 `initialize`，核对响应版本后通知 `notifications/initialized`。随后可用 `tools/list`、`tools/call`，也支持 `ping`。工具仅返回文本块中的 JSON。协议或参数错误返回 JSON-RPC 错误。调用期间发生会话不可用、服务版本不匹配或结果超限时，按[工具协议](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)返回 `isError=true` 和简短提示。

每行请求最多 64 KiB，工具 JSON 结果最多 192 KiB。`tt_handoff` 和 `tt_priority` 不接收参数。前者正文预算为 900 字符。输出按字段白名单筛选，不含任意原文。每次调用重新核对可见性，改为隐私后停止提供结果，已返回的内容无法收回。

显式加 `--with-wait` 时，`tt_wait` 默认等当前轮。传 `{"next":true,"timeout_seconds":5}` 等第一轮新工作，或用 `{"cursor":"完整游标","timeout_seconds":5}` 续等。`next` 和 `cursor` 互斥，默认等 10 秒。超时属于可处理的结果，取 `meta.wait_cursor`，确认终态后取 `meta.next_cursor`。由宿主控制总时限。不能获取答复正文、按静默推断完成或更换 SID。[状态和游标](API-TURNS.md#cli-与-mcp-游标)

## 发起、等待和继续

由宿主管理投递，`tt` 核对本机记录。下面以已有 Codex 线程为例。

1. **约定范围。** 固定项目、原线程、任务和停止条件。已经收到上一轮终态时，保留该轮 `meta.next_cursor`。否则，在投递前先建立 `--next` 的观察起点。只在已明确授权的场景发送。
2. **投递一次。** 发起方使用 [Codex 原生入口](https://learn.chatgpt.com/docs/developer-commands?surface=cli#codex-queue)。`codex queue` 面向已有会话。CLI 使用原生线程 UUID，tt 会话 ID 还带有 `codex-` 前缀。已入队但尚未观察到新轮次时，不追加第二份通知。
3. **等待和复核。** 如果事先已取得起点，用 `tt wait SID --cursor CURSOR --reply --json`。超时保留 `meta.wait_cursor`。终态后先核对轮次与执行证据，再决定是否继续。
4. **回到原线程。** 后续需求由宿主按照新授权或仍有效的任务约定提交。用户中途插话时先处理那一轮。无新增任务、只有回执时无需发送消息。

一次真实桌面试验中，后台观察进程读到了回信并退出，Codex 没有自行继续。在另一次试验中，宿主单次入队后出现了新轮次，再由 tt 核对正式回执。[实测过程和验收规则](RELAY.md)

### 为什么没有把发送放进 tt

把参数转交给一个已安装的 CLI 很容易。要让用户放心交给它自动执行，还得识别原生线程、确认投递权限、处理已入队但未唤醒、用户插话与重复发送，并保留取消和核对入口。发送还会启动模型，可能产生开销或工作区修改。

当前建议把主动操作留在已获授权的宿主。若今后验证独立发送适配器，先限定一个明确的提供方和目标，只预览待发内容，另行授权才执行。不能把历史回复直接拼成命令，不能让只读 MCP 客户端获得投递权。以上是设计边界，当前没有 `tt send`。
