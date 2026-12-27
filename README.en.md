# Token Trace

<a id="token-trace--cross-agent-session-history"></a>

[简体中文](README.md) · [Install](#install) · [Usage](docs/USAGE.md) · [CLI reference](docs/USAGE.md#命令速查) · [Documentation](docs/README.md)

Token Trace (`tt`) groups local AI coding sessions by project. Search for an error message in your browser to find the command that produced it, the original output and the surrounding code changes. You can also inspect the context and token usage of each model call.

It reads records from WorkBuddy, Codex, ZCode, DeepSeek Harness and Antigravity. It runs on Python 3.8+ with no third-party Python packages or frontend build step.

<a id="inspect-the-session-in-a-browser"></a>

![Session overview for a fictional order service with 23 model calls, 82 context blocks and one compaction](docs/figure/demo-session.png)

The drop in the chart marks a context compaction. The 29,640 characters that left the active context are still searchable in the original session.

<details>
<summary>Session list, handoff and usage dashboard</summary>

![Sessions grouped by workspace, platform and date](docs/figure/demo.png)

![Handoff entries link to their original blocks](docs/figure/demo-work-handoff.png)

![Usage and estimated cost by category](docs/figure/demo-stats.png)

</details>

## Install

| Environment | Getting started |
| --- | --- |
| Windows | Double-click [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat). Open a new terminal to use `tt`. |
| Debian / Ubuntu | Download [token-trace_all.deb](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb), run `sudo dpkg -i ./token-trace_all.deb`, then `token-trace`. |
| From source | Run `python3 -B trace_server.py` in the repository root and open [127.0.0.1:8765](http://127.0.0.1:8765/). On Windows use `py -3` in place of `python3`. |

Select a workspace and session to browse turns or search for a filename, command or error. [CLI installation and upgrades](docs/INSTALL.md) · [Source directories](docs/reference/data.md#默认读取位置)

<a id="query-your-sessions"></a><a id="trace-a-tool-call"></a>

## Test commands and results

In the order service above, a test passed locally but CI reported a failure in `TestBatchGetConcurrent`. The session contains both test runs, the patch between them and the command that fetched the CI log. Each pair of numbers identifies a tool request and its result.

![A failed race test, an edit to lru.go, a passing local run and a separate CI failure](docs/figure/demo-trace.en.svg)

`#62 → #63` confirms the local tests passed after the edit. `#72 → #73` shows the failure in CI run 18427. To check whether CI tested the same code, compare its commit with the local history in `#79 → #80`.

Run `tt sessions --here` in your project to find the session ID. Replace `SID`, the filename and the block numbers below with values from that session.

```bash
tt actions --sid SID --file lru.go       # File operations and diffs
tt commands --sid SID --q "go test"      # Test commands and results
tt around SID 62 --before 0 --after 1    # Request and the next block
tt block SID 73                          # Original CI log
```

For a background job, the first result may contain only a process ID. Follow the [polling records](docs/api-detail/sessions.md#工具执行) to the final output and exit code when available.

<a id="pick-up-a-task"></a><a id="hand-off-a-task"></a><a id="give-your-agent-access"></a>

## Cross-agent handoffs

To continue in Codex after editing the project in WorkBuddy, run the following command from the project directory.

```bash
tt handoff --here
```

If several sessions match, choose by source, time and last action, then run `tt handoff SID`. The handoff separates **completed work, failed attempts and open checks**. Each entry refers back to the original blocks. In this example `#53` requests a race fix before compaction and `#61` adds a unit test requirement afterward. The next developer can check both.

An agent with shell access can load [SKILL.md](skills/token-trace/SKILL.md), also available at `/skill` on the local service. For a client that only needs one session’s handoff and usage findings, use [read-only MCP](docs/guide/integrations.md#只读-mcp).

<a id="what-the-numbers-mean"></a><a id="investigate-context-usage"></a>

## Context and token usage

In the session overview, tool results account for **83.5%** of the archived text by character count. To investigate the cost of a particular log, open its block and inspect the calls that included it.

```bash
tt waste --here --priority    # Rank large and repeated tool results
tt compare --here --days 7    # Compare input, cache misses and retries across two weeks
```

<details>
<summary>Repeated tool output and the redacted share card</summary>

![One log of roughly 3,440 tokens appears in 16 calls with recorded input usage](docs/figure/demo-carry.en.svg)

This estimate multiplies the block’s estimated token count by the number of calls that carried it. Actual costs depend on the model and cache usage. [Counting rules](docs/reference/data.md) · [Analytics API](docs/api-detail/analytics.md)

</details>

## Architecture

`tt` reads local records without modifying them and builds an in-memory index by default. **Blocks** store messages and tool activity. **Calls** link those blocks to the context and usage of a model request. The server renders HTML and JSON on demand. The browser loads long logs in sections and requires no JavaScript.

![Five local adapters feed an index shared by the web UI, CLI and read-only API](docs/figure/architecture.svg)

[Architecture](docs/reference/architecture.md) · [Page sizes](docs/reference/benchmarks.md#readme-示例的页面体积) · [Configuration and privacy](docs/guide/config.md)

<a id="privacy"></a>

The disk index is opt-in. Some compressed records require zstd. Private sessions are excluded from public queries, though the dashboard includes their totals by default. Exported HTML may contain raw text. Check what your agent host forwards before granting access.

<a id="wait-for-another-agents-turn"></a>

## Documentation

[Documentation index](docs/README.md) · [JSON API](docs/API.md) · [Limitations](docs/reference/limits.md) · [Release notes](docs/RELEASE.md#版本与更新) (in Chinese)

[Stable v2.3.0](https://github.com/The-garden-of-sinner/token-trace/releases/tag/v2.3.0) supports the queries above with Chinese handoff labels. The **v2.3.1 development build** on `main` adds `tt handoff --here --lang en`, [`tt wait`](docs/USAGE.md#轮次等待) and [`tt relay`](docs/guide/relay.md).

<a id="try-the-demo"></a>

<details>
<summary>Offline example · Local tests and CI logs</summary>

Download the [standalone HTML file](docs/demo/demo-handoff.en.html) and open it in a browser. Expand `#63` and `#73` to compare the results. Alternatively, run the following commands in the source directory. The example uses fictional records and reads no local history.

```bash
python3 -B core/cli.py demo --handoff
python3 -B core/cli.py demo --block 63
python3 -B core/cli.py demo --block 73
```

[Other ways to run the example](docs/USAGE.md#离线演示)

</details>

## License

[MITNC-1.0](LICENSE) is a source-available license with an exclusion for Anthropic and related parties. See the license for the full terms.
