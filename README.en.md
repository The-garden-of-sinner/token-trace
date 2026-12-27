# Token Trace

<a id="token-trace--cross-agent-session-history"></a>

[简体中文](README.md) · [Install](#install) · [Command reference](docs/USAGE.md#命令速查) · [Agent access](#give-your-agent-access) · [Architecture](#architecture) · [Releases](https://github.com/The-garden-of-sinner/token-trace/releases)

Token Trace (`tt`) lets you pick up a coding task in another agent. Search local sessions for the original request, the patch a tool returned, and the command that ran after the edit. You can also read messages from before a context compaction.

It reads local files from WorkBuddy, Codex, ZCode, DeepSeek Harness and Antigravity without modifying them. The index lives in memory by default. Python 3.8+ is enough to get started, with no third-party Python packages or frontend build step.

<a id="query-your-sessions"></a><a id="hand-off-a-task"></a>

## Pick up a task

After [installing tt](#install), run this in the directory where you worked on the project.

```bash
tt handoff --here
```

With one matching session, you get a report of **completed work, past failures and open checks**. If several sessions match, choose one by source, time and last action. Pass its full session ID to `tt handoff SID`.

For example, suppose WorkBuddy changed the cache in a checkout service and you’re taking over in Codex. Each pair of numbers in this fictional trace links a tool request to its result.

![A failed concurrency test, the cache diff, a passing local test run and a CI log containing the same failure.](docs/demo-trace.en.svg)

Blocks **62–63** show a local test run that passed. Blocks **72–73** show a command that read a CI log. To tell whether that failure applies to the fix, check which commit CI run 18427 tested before deciding to rerun anything.

## Trace a tool call

Use the block numbers in the handoff to read the original records. Replace `SID`, the filename and the block numbers below with the values from your session.

```bash
tt actions --sid SID --file lru.go         # Locate the edit and its diff
tt commands --sid SID --q "go test"        # Find both test runs
tt around SID 62 --before 0 --after 1      # Inspect the command and the next block
tt block SID 73                            # Read the CI log
```

**Background jobs.** A tool may initially return just a process ID. Look for `execution.steps` in `tt commands --sid SID --json` and follow the polls to the final output and exit code. If the record ends before the result arrives, the outcome is still unknown. [How tool calls are linked](docs/API.md#codex-异步执行)

**After compaction.** When the original requests are available, the report points to the ones on either side of the compaction. In this example, block 53 asks for a race fix. Block 61 adds a requirement to write unit tests and run the full suite. A passing run alone cannot tell you whether anyone added those tests.

## Inspect the session in a browser

Open `http://127.0.0.1:8765/` and choose a session in your workspace. In **工作交接** (Handoff), click a block number to open the original record. In **会话概览** (Overview), expand a model call to see the tool output it received. The web interface is in Chinese.

![The checkout service example with 23 model calls and 82 blocks. The chart shows the change in context size after compaction.](docs/demo-session.png)

<details>
<summary>Session index, handoff and usage screenshots</summary>

The index groups sessions from five different agents under the same fictional workspace.

![Filter local history by platform and date or search the recorded text.](docs/demo.png)

The handoff links to the underlying records. Review filenames and session IDs before sharing the copyable text.

![Completed work, past failures and open checks with links to their evidence.](docs/demo-work-handoff.png)

The stats page filters whole sessions by modification date. The home page defaults to the local date of each call. [How to compare totals](docs/DATA.md#首页范围与对账)

![Usage totals, activity calendar and context composition.](docs/demo-stats.png)

</details>

<a id="what-the-numbers-mean"></a>

## Investigate context usage

Tool results make up **83.5%** of the archived text in the example, measured in characters. To see which logs kept appearing in subsequent model calls, inspect the individual blocks.

```bash
tt waste --here --priority    # Locate large or repeated tool results
tt compare --here --days 7    # Compare input, cache misses and retries across adjacent weeks
```

<details>
<summary>How one log contributed to 16 calls</summary>

![A 3,440-token log was carried into 16 calls with input usage, an estimated 55,040 token × calls.](docs/demo-carry.en.svg)

This estimate measures repeated context. Actual charges depend on the model and cache usage. WorkBuddy credits are recorded separately. [Measurement details](docs/DATA.md)

</details>

## Give your agent access

An agent with terminal access can run `tt` directly. With [SKILL.md](skills/token-trace/SKILL.md) installed, you can ask it to investigate the session.

> Find the WorkBuddy session that changed the cache in this project. Check the test commands, their outputs and any retries. List what remains unverified and cite the blocks. Don't edit files yet.

For a client that only needs a summary of one session, `tt mcp --sid SID` exposes a handoff and usage findings over stdio. These tools cannot list other sessions or read arbitrary message text. [Choosing an interface](docs/INTEGRATIONS.md)

<a id="wait-for-another-agents-turn"></a>

If the other agent is still working, the development build supports `tt wait SID --reply --json`. A `completed` turn can still contain a failed test. Sending a follow-up requires the host’s own messaging interface. [A WorkBuddy and Codex example](docs/RELAY.md)

## Install

| Environment | Installation |
| --- | --- |
| Windows | Double-click [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat), then open a new terminal. |
| Debian / Ubuntu | Download [token-trace_all.deb](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb), run `sudo dpkg -i ./token-trace_all.deb`, then run `token-trace`. |
| Web UI from source | Run `python3 -B trace_server.py` from the repository root. On Windows use `py -3 -B trace_server.py`. |
| CLI from source | In the repository root, run `uv tool install --offline .` or `pipx install .`. Then switch to the project you want to inspect. |

Queries reuse the running service or start it in the background. After upgrading, launch the new app once to load the updated service. [Startup options](docs/INSTALL.md)

The **v2.3.0 release** includes handoffs, tool history and read-only MCP access. Its handoff labels are in Chinese. The **v2.3.1 development build** on `main` adds `tt handoff --here --lang en`, `wait` and `relay`. The original records keep their language.

## Architecture

The adapters turn five different file formats into **blocks** and **model calls**. A block holds a request, reply or tool result. A call records usage and the blocks visible at that point. Follow a call back to its inputs or follow one log forward to the calls that carried it.

![Five read-only adapters feed a common index and query layer, which serves paginated HTML and a read-only JSON API.](docs/architecture.svg)

The local service handles search and aggregation. The browser receives one page at a time. Links and native `details` elements handle navigation and expansion without JavaScript.

The handoff for the example project served **16.3 KiB of HTML** plus 49.5 KiB of cacheable CSS. The browser fetches the original records when you open a block. [How we measured it](docs/BENCHMARKS.md#readme-示例的页面体积) · [Implementation](docs/ARCHITECTURE.md)

## Privacy

Disk indexing is off by default. Compressed logs need a supported zstd decoder. The available evidence depends on what each platform recorded. [Source locations and coverage](docs/DATA.md#默认读取位置)

Private sessions are excluded from agent queries. A host can send retrieved text to its model provider. Exports of real sessions may contain messages, paths and commands. Set `TRACE_TOKEN` to require authentication.

## Documentation

[Usage](docs/USAGE.md) · [Install the skill or get it from `/skill`](docs/USAGE.md#agent-接入skill) · [JSON API](docs/API.md) · [Architecture](docs/ARCHITECTURE.md) · [Benchmarks](docs/BENCHMARKS.md) · [Limitations](docs/LIMITS.md) · [Feedback](https://github.com/The-garden-of-sinner/token-trace/issues/new?template=first-use.yml)

<a id="try-the-demo"></a>

<details>
<summary>Inspect the example without any local sessions</summary>

The [checkout service example](docs/demo-handoff.en.html) contains the tool requests, diff and test output from the diagram. Download the HTML from the GitHub file view and open it offline. Expand blocks 63 and 73 to compare the two results. All records are fictional.

From a source checkout you can inspect the same records in a terminal. On Windows replace `python3` with `py -3`.

```bash
python3 -B core/cli.py demo --handoff --lang en
python3 -B core/cli.py demo --block 63
python3 -B core/cli.py demo --block 73
```

[Other ways to run the example](docs/USAGE.md#不读取本机历史的离线演示)

</details>

## License

[MITNC-1.0](LICENSE) is a source-available license with an exclusion for Anthropic and related parties. See the license for the full terms.
