# Agent 接入与协作

[安装 Skill](#安装-skill) · [查工具结果](#工具执行记录) · [接入 MCP](#只读-mcp) · [跨平台接力](#跨平台接力)

| 任务 | 入口 | 返回范围 |
| --- | --- | --- |
| 跨 Agent 记录检索 | `tt` CLI 或本机 HTTP API | 可见会话中的工具请求、返回、用户原文、调用与开销 |
| 单会话授权 | `tt mcp --sid SID` | 一份交接单和高优先级开销线索，可选短等待 |
| 轮次等待 | `tt wait SID --reply --json` | 已核实的轮次、状态、时间和可用的正式答复 |
| 发起、排队、继续会话 | 对应平台的原生客户端 | 平台受理结果。实际执行、完成和验证还需分别核对 |

`handoff` 与默认 MCP 工具从 v2.3.0 提供。下文的 `wait`、`relay` 和 MCP 等待工具从 v2.3.1 提供。

## 安装 Skill

[`SKILL.md`](../../skills/token-trace/SKILL.md) 可独立使用。将文件保存到宿主的技能目录后，在同一环境运行 `tt --help`，确认命令可用。

- **已启动服务**　在「设置 → 导出 Agent 技能」下载，或访问本机 `/skill`。Windows 单文件包也内置了该文件。
- **源码或 deb**　复制 `skills/token-trace` 目录，或把它软链到宿主的技能目录。deb 中的位置为 `/usr/share/token-trace/skills/token-trace`。

宿主可自定义路径，以下是用户级目录示例。

| Agent | 用户级 skills 路径 |
| --- | --- |
| WorkBuddy | `~/.workbuddy/skills/token-trace/SKILL.md` |
| Codex | `~/.codex/skills/token-trace/SKILL.md` |
| DSH | `~/.dsh/skills/token-trace/SKILL.md` |
| Antigravity | `~/.gemini/antigravity/skills/token-trace/SKILL.md` |

**只读任务示例**

> 用 tt 查找本项目上次失败的测试。列出命令、输出、复测结果及原文块号。不要执行历史命令。

<a id="看工具执行过程"></a>

## 工具执行记录

订单服务的交接单包含一条本地测试通过记录。核实 CI 失败是否来自旧版本，需要对照测试命令、工具返回和 CI 对应的提交。

```bash
tt handoff --here
tt actions --sid SID --file lru.go --json
tt commands --sid SID --q "go test" --json
tt timeline SID --around 62 --before 1 --after 2   # 兼容别名：tt around SID 62
tt block SID 73
```

示例中的 `SID` 和块号应替换为实际查询结果。无本机记录时可用 `tt demo --block 73` 查看[虚构样本](../demo/demo-handoff.html)。

| 记录 | 字段与内容 | 判断依据 |
| --- | --- | --- |
| 工具调用 | `idx`、工具名、参数、关联文件 | 操作类型与目标 |
| 对应返回 | `result_idx`、`link_basis`、原始结果 | 是否有写入回执、差异或明确的错误 |
| 后台执行 | `execution.steps`、`final_idx` 和退出码 | 进程终态与退出码。编号冲突时保留待核实状态 |
| 再次执行 | `failed[].retry_refs` | 同一命令后续复测的结果。保留原失败记录 |
| 远端结果 | CI 运行、实际提交与工作树 | 本地记录只能用于对照，远端结论需要相应的运行证据 |

读取日志的进程正常退出只证明读取成功。测试结论仍需核对日志正文。平台未保存完整回执时，结果列为待验证。[字段与示例](../api-detail/sessions.md#按证据交接)

<a id="什么情况下需要-mcp"></a>

## 只读 MCP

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

MCP 进程从标准输入读取客户端消息，不接受普通查询的 `--json` 或 `--fresh`。若使用源码，将 `command` 换成 Python 解释器，将 `args` 换成 `["-B", "/absolute/path/to/core/cli.py", "mcp", "--demo"]`。演示只开放 `tt_handoff`，不启动本机服务。

### MCP stdio 协议

`tt mcp --sid SID` 或 `tt mcp --demo` 使用 [MCP 2025-11-25 的 stdio 传输](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)，采用 UTF-8 的逐行 JSON-RPC 2.0 消息。真实模式复用 [HTTP 查询](../API.md)，不新增监听端口。

客户端先发 `initialize`，核对响应版本后通知 `notifications/initialized`。随后可用 `tools/list`、`tools/call`，也支持 `ping`。工具仅返回文本块中的 JSON。协议或参数错误返回 JSON-RPC 错误。调用期间发生会话不可用、服务版本不匹配或结果超限时，按[工具协议](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)返回 `isError=true` 和简短提示。

每行请求最多 64 KiB，工具 JSON 结果最多 192 KiB。`tt_handoff` 和 `tt_priority` 不接收参数。前者正文预算为 900 字符。输出按字段白名单筛选，不含任意原文。每次调用重新核对可见性，改为隐私后停止提供结果，已返回的内容无法收回。

显式加 `--with-wait` 时，`tt_wait` 默认等当前轮。传 `{"next":true,"timeout_seconds":5}` 等第一轮新工作，或用 `{"cursor":"完整游标","timeout_seconds":5}` 续等。`next` 和 `cursor` 互斥，默认等 10 秒。超时属于可处理的结果，取 `meta.wait_cursor`，确认终态后取 `meta.next_cursor`。由宿主控制总时限。不能获取答复正文、按静默推断完成或更换 SID。[状态和游标](../api-detail/turns.md#cli-与-mcp-游标)

<a id="发起等待和继续"></a>

## 跨平台接力

宿主负责在目标线程投递消息，`tt` 负责核对本机记录。本例使用已有的 Codex 线程。

1. **约定范围。** 固定项目、原线程、任务和停止条件。已经收到上一轮终态时，保留该轮 `meta.next_cursor`。否则，在投递前先建立 `--next` 的观察起点。只在已明确授权的场景发送。
2. **投递一次。** 发起方使用 [Codex 原生入口](https://learn.chatgpt.com/docs/developer-commands?surface=cli#codex-queue)。`codex queue` 面向已有会话。CLI 使用原生线程 UUID，tt 会话 ID 还带有 `codex-` 前缀。已入队但尚未观察到新轮次时，不追加第二份通知。
3. **等待和复核。** 如果事先已取得起点，用 `tt wait SID --cursor CURSOR --reply --json`。超时保留 `meta.wait_cursor`。终态后先核对轮次与执行证据，再决定是否继续。
4. **回到原线程。** 后续需求由宿主按照新授权或仍有效的任务约定提交。用户中途插话时先处理那一轮。无新增任务、只有回执时无需发送消息。

一次真实桌面试验中，后台观察进程读到了回信并退出，Codex 没有自行继续。在另一次试验中，宿主单次入队后出现了新轮次，再由 tt 核对正式回执。[实测过程和验收规则](relay.md)

### 宿主的投递权限

投递可能启动模型、产生开销或修改工作区。宿主负责确认目标线程与授权、核查入队状态、防止重复发送，并处理用户插话和取消。

`tt` 不提供 `send` 命令。历史回复不能直接拼成待执行的命令，只读 MCP 客户端也没有投递权。
