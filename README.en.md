# Token Trace

[简体中文](README.md) · [Download latest](https://github.com/The-garden-of-sinner/token-trace/releases/latest) · [Quick start](#quick-start) · [Handoffs](#cross-agent-handoffs) · [Inspect records](#inspect-tool-calls-and-output) · [Prompts](#prompts-by-task) · [Usage](#context-and-usage) · [Docs](docs/README.md)

**Token Trace (`tt`) is a local session index for sharing context across AI coding agents.** Search conversations, tool calls and raw output by project, resume earlier work and inspect token usage.

Supports WorkBuddy, Codex, ZCode, DeepSeek Harness, Antigravity and OpenCode. Session files are read-only. The default index lives in memory. No third-party Python packages or JavaScript required.

![Token Trace indexes five local log sources so agents can resume tasks, check original records by block ID and review token usage](docs/figure/overview.en.svg)

## Quick start

Requires Python 3.8+. Some compressed logs need [zstd](docs/reference/data.md#各平台的统计口径).

- **Windows**　Download and double-click [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat).
- **Linux**　Install the [deb package](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb) and run `token-trace`.

It opens the [local dashboard](http://127.0.0.1:8765/) for you; in any project terminal `tt` is ready and `tt --help` lists the main commands (with compatibility aliases in the footer). Headless start, running from source and upgrades: [INSTALL.md](docs/INSTALL.md).

Before handing work to an agent, install the [Skill](docs/guide/integrations.md#安装-skill); you can also copy [SKILL.md](skills/token-trace/SKILL.md) from this repository, or download it from [http://127.0.0.1:8765/skill](http://127.0.0.1:8765/skill) once the server is running, into the agent's skills directory.

## Cross-agent handoffs

From your project directory:

```bash
tt handoff --here --lang en
```

A single match shows the latest request, reply and suggested next step. **Completed work, failed attempts and open checks** link to original blocks you can inspect with `tt timeline --around` (alias `tt around`). With several matches, choose by source, time, request topic and last action, then copy the matching `tt handoff SID --lang en` command.

English text mode shows labels and block numbers. The web view, Chinese text and JSON include conversation excerpts by default. Each candidate can show up to 160 characters of title and recent requests. Short follow-ups include earlier requests when available. Use `--evidence-only` to omit them, or `tt brief SID --last 10` to read more of the exchange.

For example, WorkBuddy edited the order service cache. To investigate a CI failure in Codex, give it this prompt.

> Use tt to find the WorkBuddy session that changed this project's cache. Check the last edit, local tests and CI log. List what remains unverified and cite the original block numbers. Don't edit any files yet.

*(Dashboard screenshots and the architecture diagram below are currently in Simplified Chinese.)*

![Handoff entries link to their original blocks](docs/figure/demo-work-handoff.png)

![A failed race test, an edit to lru.go, a passing local run and a separate CI failure](docs/figure/demo-trace.en.svg)

In this fictional session, `#62 → #63` confirms that the local tests passed. The CI log in `#72 → #73` still shows the same failure. Compare the commit tested by run 18427 with the local history in `#79 → #80` before concluding that CI tested the fix.

## Inspect tool calls and output

Click a block number in the web handoff to read the original record. In a terminal, query by file, command or block (numbers match the diagram above):

```bash
tt actions --sid SID --file lru.go               # File operations and diffs
tt commands --sid SID --q "go test"              # Test commands and results
tt timeline SID --around 62 --before 0 --after 1 # Request and the next block (alias: tt around)
tt block SID 73                                  # Original CI log
```

For a background job, the first result may contain only a process ID. Follow the [polling records](docs/api-detail/sessions.md#工具执行) to the final output and exit code when available.

Images embedded in Codex records can be inspected or saved on demand by block number: `tt images SID 73 --save /tmp/tt-images` (see [embedded images](docs/api-detail/sessions.md#块内嵌图片)).

<a id="example-prompts"></a>

## Prompts by task

Send these prompts to an agent that can run `tt`. [Skill setup](docs/guide/integrations.md#安装-skill) · [SKILL.md](skills/token-trace/SKILL.md) · Running server: `http://127.0.0.1:8765/skill`

### Handoffs and verification

- **Recover requirements after compaction**

  > Use tt to compare my requests before and after compaction. List additions, corrections and open tasks with block numbers.

- **Reproduce the first passing test**

  > Use tt to compare the first passing run with the latest failure. Check the commands, directories and outputs. Flag gaps.

- **Wait for another agent**

  > Use tt to wait for the current turn in `SID`. Report the end time and reply, then verify the test output. Keep the cursor on timeout.

<a id="wait-for-another-agents-turn"></a>

[`tt wait SID --reply --json`](docs/USAGE.md#轮次等待) reads the status and reply. Replace `SID` with the full session ID. The host handles [delivery and wake-up](docs/guide/relay.md).

### Document history and reuse

- **Recover an earlier draft**

  > Use tt to recover the previous draft of this report. List changes by section and flag missing text. Keep the current file intact.

- **Reuse a workflow**

  > Use tt to find last month's report session. Draft a report for this quarter using the same sources, structure and tone.

### Context and tool costs

- **Inspect repeated instructions**

  > Use tt to rank repeated plugin descriptions and skill lists by context usage. Show which have recorded calls and where usage is unknown.

- **Compare tool costs**

  > Use tt to compare Bash calls over two weeks. List repeated commands, large outputs, retries and any recorded credits.

## Context and usage

![Session overview for a fictional order service with 23 model calls, 82 context blocks and one compaction](docs/figure/demo-session.png)

The chart shows one context compaction. Browse a model call to inspect its context or search for text that predates compaction. Tool results account for **83.5%** of the archived characters. Open a log block to see which later calls included it.

```bash
tt waste --here --priority    # Rank large and repeated tool results
tt compare --here --days 7    # Compare input, cache misses and retries across two weeks
```

`waste` starts with the 12 most recently modified matching sessions. Add `--max-sessions 0` for the entire project or `--reason repeated_read` for repeated reads. By default, `compare` includes all matching sessions across both periods and shows how many contributed to each.

Full scans show progress in the terminal. Press Ctrl+C to cancel. In scripts, add `--progress` to send progress to stderr and keep stdout available for JSON.

Carried tokens multiply a block's estimated tokens by calls that carried it with recorded input usage. Actual costs also depend on model prices and cache hits. [Counting rules](docs/reference/data.md) · [Analytics API](docs/api-detail/analytics.md)

<details>
<summary>Session list and usage dashboard</summary>

![Sessions grouped by workspace, platform and date](docs/figure/demo.png)

![Usage and estimated cost by category](docs/figure/demo-stats.png)

</details>

## Privacy and local boundaries

`tt` reads existing local session records without modifying or writing them back, and never runs historical commands. The index starts in memory; the disk cache is opt-in (`--cache-db`). Private sessions are excluded from public queries, while the dashboard keeps their totals by default. Built-in carry share cards contain only numeric stats and no raw text; exported HTML and screenshots of real sessions may contain raw text, so check the forwarding scope before sharing with an agent or anyone else. See [Configuration and privacy](docs/guide/config.md).

## Architecture

`tt` parses every source into **context blocks** and **model calls**. Block numbers connect messages and tool results to each call's context and usage. The server renders HTML and JSON on demand and serves long logs in sections; the CLI and read-only MCP query the same local server.

[Architecture diagram and implementation](docs/reference/architecture.md#架构一览) · [Page sizes](docs/reference/benchmarks.md#readme-示例的页面体积)

## Documentation

The linked documentation is currently in Chinese (except the English offline HTML example).

- Start: [Documentation index](docs/README.md) · [Usage guide](docs/USAGE.md) · [Install and upgrade](docs/INSTALL.md) · [Features and UI](docs/guide/features.md)
- Agents: [Skill setup](docs/guide/integrations.md#安装-skill) · [Read-only MCP](docs/guide/integrations.md#只读-mcp) · [Delivery and wake-up](docs/guide/relay.md)
- Data and API: [JSON API](docs/API.md) · [Sessions and handoff fields](docs/api-detail/sessions.md) · [Counting rules](docs/reference/data.md) · [Architecture](docs/reference/architecture.md)
- More: [Configuration and privacy](docs/guide/config.md) · [Limitations](docs/reference/limits.md) · [Release notes](docs/RELEASE.md#版本与更新) · Current version `v2.3.2`

<details>
<summary>Offline example · Local tests and CI logs</summary>

Download the [standalone HTML file](docs/demo/demo-handoff.en.html) and open it in a browser. Expand `#63` and `#73` to compare the results. Alternatively, run the following commands in the source directory. The example uses fictional records and reads no local history.

```bash
python3 -B core/cli.py demo --handoff --lang en
python3 -B core/cli.py demo --block 63
python3 -B core/cli.py demo --block 73
```

[Other ways to run the example](docs/USAGE.md#离线演示)

</details>

## License

[MITNC-1.0](LICENSE) is a source-available license with an exclusion for Anthropic and related parties. See the license for the full terms.
