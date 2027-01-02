# Token Trace

[简体中文](README.md) · [Download latest](https://github.com/The-garden-of-sinner/token-trace/releases/latest) · [Quick start](#quick-start) · [Examples](#examples) · [Dashboard](#dashboard-and-usage) · [Handoff walkthrough](docs/guide/handoff-example.md) · [Docs](docs/README.md)

**Token Trace (`tt`) is a local session index for sharing context across AI coding agents.** Search conversations, tool calls and raw output by project, resume earlier work and inspect token usage.

Supports WorkBuddy, Codex, ZCode, DeepSeek Harness, Antigravity and OpenCode. Session files are read-only. The default index lives in memory. No third-party Python packages or JavaScript required.

![Token Trace indexes six local log sources so agents can resume tasks, check original records by block ID and review token usage](docs/figure/overview.en.svg)

## Quick start

Requires Python 3.8+. Some compressed logs need [zstd](docs/reference/data.md#各平台的统计口径).

- **Windows**　Download and double-click [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat).
- **Linux**　Install the [deb package](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb) and run `token-trace`.

It opens the [local dashboard](http://127.0.0.1:8765/) for you; in any project terminal `tt` is ready (`tt --help` lists the main commands). Headless start, running from source, uv/pipx install and upgrades: [INSTALL.md](docs/INSTALL.md).

Before asking an agent to use `tt`, install the [Skill](docs/guide/integrations.md#安装-skill): copy [SKILL.md](skills/token-trace/SKILL.md) from this repo, or download it from [http://127.0.0.1:8765/skill](http://127.0.0.1:8765/skill) once the server is running, into the agent's skills directory.

<a id="example-prompts"></a>

## Examples

Once the skill is installed, just ask in plain language. The first five cover everyday tasks; the sixth waits for another agent to finish its current turn.

### 1. Reuse an earlier workflow on the same platform

> Use `tt` to pull up my session from last month's report A. Follow the same sources, structure and tone to draft annual summary B.

**What the agent does next:** Runs `tt search "report A" --from YYYY-MM-DD --to YYYY-MM-DD` (plus `--src` if needed) to locate the session, reads each turn's request and final output via `tt brief SID --last 10 --per-turn`, and fetches specific blocks or referenced files with `tt block SID <idx>` and `tt actions --sid SID`.

### 2. Take over from another agent and check for gaps first

> Use `tt` to check what *WorkBuddy* just changed in the cache. Make sure nothing was missed or left untested, then continue from there.

**What the agent does next:** Runs `tt handoff --here --src workbuddy --lang en` (excluding the current session by default) to get the latest request, edits, failed attempts and open checks; runs `tt audit SID` to verify earlier "done" claims against tool receipts; inspects diffs or logs via `tt actions --sid SID --file ...`, `tt commands --sid SID` and `tt block SID <idx>`; and checks the live `git status` before editing.

### 3. Recover text lost to compaction or the first passing test command

> Didn't you back up the previous draft before rewriting it? Check this session's history with `tt` and bring it back.
>
> Why is this failing again? Check with `tt` for the exact command and flags from the first time the tests passed.

**What the agent does next:** Runs `tt handoff SID` to see compaction boundaries (passing `SID` explicitly won't exclude the current session); searches earlier requests with `tt search "keyword" --sid SID --kind user`; checks pre-edit records via `tt actions --sid SID` and `tt block SID <idx>`; and compares the first passing run against the latest failure using `tt commands --sid SID --q "pytest"` (or `go test`) and `tt timeline SID --around <idx>`.

### 4. Find plugins and skills hogging context without much use

> Use `tt` to see which plugins and skills keep taking up context even though I barely use them.

**What the agent does next:** Runs `tt waste --here --priority` (with `--max-sessions 0` for the whole project) to rank repeatedly injected plugin instructions and skill lists by carried tokens, then cross-checks `tt actions --here` and `tt search` to separate items with recorded calls from those where no call was visible (without treating "not observed" as "never used").

### 5. Check whether a tool's usage and retries are worth optimizing

> Use `tt` to see if `bash` calls and failed retries spiked lately, roughly how many tokens or credits they burned, and whether it's worth optimizing.

**What the agent does next:** Runs `tt compare --here --days 7` to compare input tokens, cache misses and retries across the last two weeks; aggregates carried tokens per tool across all matching sessions with `tt waste --here --by-tool`; and drills into large outputs, repeated reads (`--reason repeated_read`) and failing commands (`tt commands --here`) alongside recorded credits or estimated cost.

### 6. Wait for another agent's turn and bring back the result

> I just asked *OpenCode* (or *Codex*) to fix that unit test. Wait with `tt` until its turn finishes and bring back the summary and test result.

**What the agent does next:** Calls `tt wait SID --reply --json` read-only (passing `--next` before sending when waiting for a future turn), keeps `meta.wait_cursor` to continue after a timeout, checks `ended_at` and `final_reply` on terminal status, and verifies the actual test output with `tt commands --sid SID` or `tt audit SID`. Delivery and wake-up are handled by the host; see [cross-platform relay](docs/guide/relay.md).

> Images embedded in Codex records are stored as placeholders in the index. Inspect or save them on demand by block ID with `tt images SID <idx> --save /tmp/tt-images` (see [embedded images](docs/api-detail/sessions.md#块内嵌图片)).

## Dashboard and usage

*(Dashboard screenshots and linked documentation below are currently in Simplified Chinese, except the English offline HTML demo and English trace SVG.)*

![Sessions grouped by workspace, platform and date](docs/figure/demo.png)

<details>
<summary>Session overview and usage dashboard</summary>

![Session overview for a fictional order service with 23 model calls, 82 context blocks and one compaction](docs/figure/demo-session.png)

![Usage and estimated cost by category](docs/figure/demo-stats.png)

</details>

From a terminal you can also inspect context waste and compare two periods directly:

```bash
tt waste --here --priority    # Rank large and repeated tool results (latest 12 sessions; --max-sessions 0 for all)
tt compare --here --days 7    # Compare input, cache misses and retries across two weeks (all matching sessions)
```

Full scans print live progress in the terminal and can be cancelled with Ctrl+C; add `--progress` in scripts to send progress to stderr while keeping stdout clean JSON. Carried tokens multiply a block's estimated tokens by calls that carried it with recorded input usage; actual cost also depends on model prices and cache hits. [Counting rules](docs/reference/data.md) · [Analytics API](docs/api-detail/analytics.md)

## Cross-agent handoff walkthrough

For a step-by-step look at a handoff sheet, block-by-block evidence checks and CI verification (using the fictional order-service cache example), see the standalone guide:

- **[Cross-agent handoff walkthrough (Chinese)](docs/guide/handoff-example.md)** — screenshots, `tt actions` / `tt commands` / `tt timeline` / `tt block` commands, and [English trace SVG](docs/figure/demo-trace.en.svg)

<details>
<summary>Offline example · No local history needed</summary>

Download [demo-handoff.en.html](docs/demo/demo-handoff.en.html) and open it in a browser, expanding `#63` and `#73` to compare results. Or replay the same fictional session from source:

```bash
python3 -B core/cli.py demo --handoff --lang en
python3 -B core/cli.py demo --block 63
python3 -B core/cli.py demo --block 73
```

[Other ways to run the example](docs/USAGE.md#离线演示)

</details>

## Privacy and local boundaries

`tt` reads existing local session records without modifying or writing them back, and never runs historical commands. The index starts in memory; the disk cache is opt-in (`--cache-db`). Private sessions are excluded from public queries, while the dashboard keeps their totals by default. Built-in carry share cards contain only numeric stats and no raw text; exported HTML and screenshots of real sessions may contain raw text, so check the scope before sharing. See [Configuration and privacy](docs/guide/config.md).

## Architecture

`tt` parses every source into **context blocks** and **model calls**. Block numbers connect messages and tool results to each call's context and usage. The server renders HTML and JSON on demand and serves long logs in sections; the CLI and read-only MCP query the same local server.

[Architecture diagram and implementation](docs/reference/architecture.md#架构一览) · [Page sizes](docs/reference/benchmarks.md#readme-示例的页面体积)

## Documentation

- Start: [Documentation index](docs/README.md) · [Usage guide](docs/USAGE.md) · [Install and upgrade](docs/INSTALL.md) · [Features and UI](docs/guide/features.md)
- Agents and examples: [Handoff walkthrough](docs/guide/handoff-example.md) · [Skill setup](docs/guide/integrations.md#安装-skill) · [Read-only MCP](docs/guide/integrations.md#只读-mcp) · [Delivery and wake-up](docs/guide/relay.md)
- Data and API: [JSON API](docs/API.md) · [Sessions and handoff fields](docs/api-detail/sessions.md) · [Counting rules](docs/reference/data.md) · [Architecture](docs/reference/architecture.md)
- More: [Configuration and privacy](docs/guide/config.md) · [Limitations](docs/reference/limits.md) · [Release notes](docs/RELEASE.md#版本与更新) · Current version `v2.3.2`

## License

[MITNC-1.0](LICENSE) is a source-available license with an exclusion for Anthropic and related parties. See the license for the full terms.
