# Token Trace

<a id="token-trace--cross-agent-session-history"></a>

[简体中文](README.md) · [Download v2.3.1](https://github.com/The-garden-of-sinner/token-trace/releases/tag/v2.3.1) · [Quick start](#quick-start) · [Handoffs](#cross-agent-handoffs) · [Example prompts](#example-prompts) · [Docs](docs/README.md)

**Token Trace (`tt`) is a local session index for sharing context across AI coding agents.** Search conversations, tool calls and raw output by project, resume earlier work and inspect token usage.

Supports WorkBuddy, Codex, ZCode, DeepSeek Harness and Antigravity. Session files are read-only. The default index lives in memory. No third-party Python packages or JavaScript required.

![Token Trace indexes five local session sources read-only. Codex and WorkBuddy can review each other's changes and tests. Developers can inspect commands, output and token usage.](docs/figure/overview.en.svg)

<a id="install"></a>

## Quick start

Requires Python 3.8+. Some compressed logs need [zstd](docs/reference/data.md#各平台的统计口径).

- **Windows**　Download and double-click [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat).
- **Linux**　Install the [deb package](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb) and run `token-trace`.

Open the [local dashboard](http://127.0.0.1:8765/) or start a new terminal in your project to use `tt`. [Running from source and upgrading](docs/INSTALL.md)

<a id="pick-up-a-task"></a><a id="hand-off-a-task"></a><a id="give-your-agent-access"></a>

## Cross-agent handoffs

From your project directory, look up earlier sessions in the same workspace.

```bash
tt handoff --here --lang en
```

A single match gives you a handoff with **completed work, failed attempts and open checks**, each linked to the original blocks. If several sessions match, choose by source, time and last action, then run `tt handoff SID --lang en`.

For example, WorkBuddy edited the order service cache. To investigate a CI failure in Codex, give it this prompt.

> Use tt to find the WorkBuddy session that changed this project's cache. Check the last edit, local tests and CI log. List what remains unverified and cite the original block numbers. Don't edit any files yet.

![A failed race test, an edit to lru.go, a passing local run and a separate CI failure](docs/figure/demo-trace.en.svg)

In this fictional session, `#62 → #63` confirms that the local tests passed. The CI log in `#72 → #73` still shows the same failure. Compare the commit tested by run 18427 with the local history in `#79 → #80` before concluding that CI tested the fix.

### Example prompts

[Install the skill](docs/guide/integrations.md#安装-skill) to help an agent choose the right query. The [standalone SKILL.md](skills/token-trace/SKILL.md) is also available at `/skill` on the local service.

| Task | Prompt |
| --- | --- |
| Reuse a workflow | Use tt to find the session where we wrote last month's project report. Draft this quarter's report from the current records using the same sources, structure and tone. |
| Recover earlier text | Use tt to find the text and diff from before the last rewrite of this report. Flag any gaps and leave the current file untouched. |
| Recover requirements after compaction | Use tt to compare my messages on either side of the last compaction. List additions, corrections and outstanding work with block numbers. |
| Reproduce a passing test | Use tt to find the first passing run of this test. Compare its command, working directory and output with the latest failure. Identify differences in flags and environment. |
| Wait for an agent | Use tt to wait for the current turn in session `SID`. Report its end time and final reply, then check the test results. Keep the cursor if the wait times out. |
| Inspect repeated instructions | Use tt to rank repeated plugin descriptions and skill lists in this project by context usage. Distinguish recorded invocations from uncertain usage. |
| Analyze tool costs | Use tt to compare Bash calls in the last seven days with the previous seven. Identify repeated commands, large outputs and retries. Check recorded credits where available. |

<a id="wait-for-another-agents-turn"></a>

Replace `SID` with the full session ID. `tt wait SID --reply --json` observes the turn. The host handles message delivery and wake-up. [Waiting](docs/USAGE.md#轮次等待) · [Relay verification](docs/guide/relay.md) · [Read-only MCP for one session](docs/guide/integrations.md#只读-mcp)

<a id="query-your-sessions"></a><a id="trace-a-tool-call"></a>

## Test commands and results

Open a block number in the web handoff to read the original record. In a terminal, run `tt sessions --here` to pick a session. The following examples use the filename and block numbers from the diagram.

```bash
tt actions --sid SID --file lru.go       # File operations and diffs
tt commands --sid SID --q "go test"      # Test commands and results
tt around SID 62 --before 0 --after 1    # Request and the next block
tt block SID 73                          # Original CI log
```

For a background job, the first result may contain only a process ID. Follow the [polling records](docs/api-detail/sessions.md#工具执行) to the final output and exit code when available.

<a id="inspect-the-session-in-a-browser"></a>

## Sessions and token usage

![Session overview for a fictional order service with 23 model calls, 82 context blocks and one compaction](docs/figure/demo-session.png)

The chart shows one context compaction. Browse a model call to inspect its context or search for text that predates compaction. Tool results account for **83.5%** of the archived characters. Open a log block to see which later calls included it.

<a id="what-the-numbers-mean"></a><a id="investigate-context-usage"></a><a id="context-and-token-usage"></a>

```bash
tt waste --here --priority    # Rank large and repeated tool results
tt compare --here --days 7    # Compare input, cache misses and retries across two weeks
```

<details>
<summary>Session list, handoff and usage dashboard</summary>

![Sessions grouped by workspace, platform and date](docs/figure/demo.png)

![Handoff entries link to their original blocks](docs/figure/demo-work-handoff.png)

![Usage and estimated cost by category](docs/figure/demo-stats.png)

</details>

<details>
<summary>Repeated tool output and the redacted share card</summary>

![One log of roughly 3,440 tokens appears in 16 calls with recorded input usage](docs/figure/demo-carry.en.svg)

This estimate multiplies the block’s estimated token count by the number of calls that carried it. Actual costs depend on the model and cache usage. [Counting rules](docs/reference/data.md) · [Analytics API](docs/api-detail/analytics.md)

</details>

## Architecture

`tt` parses **context blocks** and **model calls**. Block numbers connect messages and tool results to each call's context and usage. The server renders HTML and JSON on demand and serves long logs in sections.

![Five local adapters feed an index shared by the web UI, CLI and read-only API](docs/figure/architecture.svg)

[Architecture](docs/reference/architecture.md) · [Page sizes](docs/reference/benchmarks.md#readme-示例的页面体积) · [Configuration and privacy](docs/guide/config.md)

<a id="privacy"></a>

The disk index is opt-in. Some compressed records require zstd. Private sessions are excluded from public queries, though the dashboard includes their totals by default. Exported HTML may contain raw text. Check what your agent host forwards before granting access.

## Documentation

[Documentation index](docs/README.md) · [JSON API](docs/API.md) · [Limitations](docs/reference/limits.md) · [Release notes](docs/RELEASE.md#版本与更新) (in Chinese)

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
