# 跨 Agent 交接示例：订单服务缓存排查

[项目首页](../../README.md) · [English overview](../../README.en.md) · [文档目录](../README.md) · [会话接续说明](../USAGE.md#会话接续)

本文用一段虚构的「订单服务缓存排查」记录，演示怎样用 `tt` 从 *WorkBuddy* 交接到 *Codex*，再按块号回查改动、本地测试和 CI 日志。所有命令和编号都对应固定的虚构样本，不读取本机历史。

## 1. 先找到要接手的会话

在项目目录运行：

```bash
tt handoff --here
```

- 只有一个匹配时，交接单会列出最近请求、助手回复、建议核查的下一步，以及带块号的**已完成、曾失败、待验证**证据。
- 有多个候选时，先看每条的最近请求（遇到“继续”“再测一次”这样的短追问，还会带上此前的要求）。选定后复制对应的 `tt handoff SID` 命令。
- 网页、中文 CLI 和 JSON 默认带对话节选，候选列表每条最多 160 字；只需要证据时加 `--evidence-only`；想多看几轮原话和操作记录，用 `tt brief SID --last 10`。
- 英文输出可在命令后加 `--lang en`（英文文本默认只显示标签和块号）。

## 2. 交接场景与对照过程

假设 *WorkBuddy* 刚刚修改了订单服务的缓存逻辑，接下来想让 *Codex* 接着查 CI 为什么还报失败。在能运行命令行的助手中直接说：

> 用 `tt` 看一下 *WorkBuddy* 刚才改缓存那个会话，核对下最后一次改动、本地测试和 CI 日志，有哪些还没验证的列给我，先别改代码。

![交接单按状态列出操作，点击块号可核对原文](../figure/demo-work-handoff.png)

![首次并发测试失败，修改 lru.go 后本地测试通过，读取 CI 日志时发现同名失败](../figure/demo-trace.svg)

*英文轨迹图：[demo-trace.en.svg](../figure/demo-trace.en.svg)。*

这段虚构记录里：

- `#54 → #55`：首次并发测试失败（`TestBatchGetConcurrent`）。
- `#57 → #58`：修改 `lru.go`，返回修改差异。
- `#62 → #63`：本地 `go test` 通过。
- `#72 → #73`：读取 CI 日志时，仍看到同名失败。

只看到本地通过和 CI 失败还不能直接下结论，必须核对 CI 运行 `18427` 测试的是哪个提交，以及 `#79 → #80` 里的本地提交列表。

## 3. 在终端回查原文

网页里点击交接单的块号即可展开原文。终端里按文件、命令或块号查询（以下编号对应上图，实际使用时把 `SID` 换成完整会话 ID）：

```bash
tt actions --sid SID --file lru.go               # 文件操作与对应的差异
tt commands --sid SID --q "go test"              # 测试命令与返回
tt timeline SID --around 62 --before 0 --after 1 # 请求及紧邻的结果（兼容别名 tt around）
tt block SID 73                                  # CI 日志原文
```

补充两条边界：

- 后台任务的首次返回可能只有进程编号。记录完整时，可沿[轮询记录](../api-detail/sessions.md#工具执行)核对最终输出和退出码。
- Codex 记录里的内嵌图片不进入文本索引，需要原图时按块号取：`tt images SID 73 --save /tmp/tt-images`，详见[块内嵌图片](../USAGE.md#块内嵌图片)。

## 4. 离线练习

不想读取本机会话时，可以直接下载单文件 HTML 用浏览器打开，展开 `#63` 和 `#73` 对照结果：

- 中文：[demo-handoff.html](../demo/demo-handoff.html)
- English：[demo-handoff.en.html](../demo/demo-handoff.en.html)

也可以在源码目录直接回放同一份虚构样本：

```bash
python3 -B core/cli.py demo --handoff
python3 -B core/cli.py demo --block 63
python3 -B core/cli.py demo --block 73
```

更多演示选项见[离线演示](../USAGE.md#离线演示)。
