# Token Trace · Cross-agent session history

[简体中文](README.md)　[Install](#install)　[Trace a tool call](#query-your-sessions)　[Agent access](#give-your-agent-access)　[Releases](https://github.com/The-garden-of-sinner/token-trace/releases/latest)

**Git shows the patch. Which test command ran against it, and what came back?**

Token Trace (`tt`) links user requests, tool calls and results across local coding sessions. When you switch agents, inspect the original command, a retry or the user’s exact request before compaction.

## Try the demo

WorkBuddy fixed a race in the checkout service. Codex takes over. Local tests look green, yet the CI log contains the same failure.

![A fictional tool trace showing a failed test, a cache edit, a local pass and a CI log that still needs a commit check.](docs/demo-trace.en.svg)

**#62 → #63** ran the local suite. **#72 → #73** read a log. Compare the local commits at #79 → #80 with the revision CI tested before reporting that the fix passed.

[English exercise](docs/demo-handoff.en.html) · [中文练习](docs/demo-handoff.html)　Use the [download button](https://docs.github.com/en/repositories/working-with-files/using-files/downloading-files-from-github#downloading-a-single-file) on the GitHub file page and open the saved HTML. The 12 KB file works offline with fictional data.

With uv and Git you can also try the **v2.3.0 release** from any directory. uv downloads and caches the code. The demo never reads your sessions.

```bash
uvx --from git+https://github.com/The-garden-of-sinner/token-trace@v2.3.0 tt demo --lang en
```

## Install

Python 3.8+ with no third-party Python dependencies. The web UI works without JavaScript.

| Environment | Start here |
| --- | --- |
| Windows | Double-click [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat). Open a new terminal after installation. |
| Debian / Ubuntu | Install [token-trace_all.deb](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb) with `sudo dpkg -i ./token-trace_all.deb`. Run `token-trace`. |
| Source checkout | Run `python3 -B core/cli.py demo --handoff --lang en`. Replace `tt` below with `python3 -B core/cli.py` from the repository root. On Windows use `py -3 -B core/cli.py`. |

For a persistent CLI from this checkout use `uv tool install --offline .` or `pipx install .`. After upgrading the app, launch it once to switch services. Ordinary queries reuse the running service.

**Version guide**　v2.3.0 supports handoffs, tool history and scoped MCP access. The **v2.3.1 development build** adds English handoffs, waiting, receipt verification and the browser exercise. Use `tt demo --html handoff.html --lang en` to generate a fresh copy.

## Query your sessions

### Hand off a task

In your project directory, run `tt handoff --here`. If several sessions match, use the source, time and last action to select one. Replace `SID` with the full ID and the block numbers with those from your report.

```bash
tt handoff SID
tt actions --sid SID --file lru.go
tt commands --sid SID --q "go test"
tt around SID 62 --before 1 --after 2
tt block SID 63
```

Add `--lang en` to either handoff command in the development build. From source, use `python3 -B core/cli.py demo --block 73` to follow a demo citation. Original messages retain their language.

| Question | Evidence to check |
| --- | --- |
| What did the user ask for? | `tt brief SID` and `tt search "singleflight" --sid SID --kind user`. Open the requests on either side of compaction. |
| Was the edit applied? | Follow the tool request to its diff or write receipt. Compare with the current working tree. |
| Did the process exit? | `tt commands --sid SID --json` links `idx` to `result_idx`. Follow `execution.steps` when present to find the final poll and exit code. |
| Did a later run pass? | `tt handoff SID --json` keeps earlier failures and links later passes of the same command through `retry_refs`. |

Missing results stay unverified. [Evidence rules](docs/API.md#按证据交接) · [Reproduce the 15 fixed cases](scripts/benchmark_handoff.py)

### Wait for another agent's turn

For a request already sent, run `tt wait SID --reply --json`. Use `--next` before a future request. A completed turn can report a failed test. On timeout, resume with `meta.wait_cursor`. After a terminal result, use `meta.next_cursor` to receive the following turn in order.

The observer needs a supported source event to confirm completion. A quiet session alone cannot confirm it. [Worked example](docs/RELAY.md) · [Exit codes](docs/USAGE.md#等待一轮工作结束)

### Give your agent access

| Need | Interface |
| --- | --- |
| Trace tool input and output | Use the CLI. [SKILL.md](skills/token-trace/SKILL.md) teaches an agent how to find and verify evidence. It is also available at `/skill`. |
| Expose just one selected session to an MCP client | `tt mcp --sid SID` offers `tt_handoff` and `tt_priority` over stdio. Opt in to status-only short waits with `--with-wait`. These tools cannot browse other sessions, read full transcripts or send messages. |
| Continue a Codex conversation | Use the host's authorized native interface. `tt wait` observes a turn. `tt relay` checks an agreed receipt. Neither sends prompts. |

[Integration guide](docs/INTEGRATIONS.md) · [HTTP API](docs/API.md) · [MCP setup](docs/USAGE.md#只读-mcp-接入)

## What the numbers mean

`tt waste --here --priority` identifies tool results worth inspecting. `tt compare --here --days 7` compares input, cache misses and retries across adjacent weeks. Check the workload before inferring savings.

<details>
<summary>One log across 16 calls and a sample session index</summary>

![One log appeared in 16 calls with input usage, an estimated 55,040 token × calls](docs/demo-carry.en.svg)

Carried volume is an estimate. Billing depends on cache usage and model pricing. WorkBuddy also reports actual credits.

![Local session index showing five sources](docs/demo.png)

</details>

## Privacy

Token Trace reads local WorkBuddy, Codex, ZCode, DeepSeek Harness and Antigravity history without modifying the source files. Compressed sources need a supported zstd decoder. The optional disk index is off by default.

The default service listens on `127.0.0.1:8765`. Set `TRACE_TOKEN` to require authentication. Private sessions are excluded from agent queries. A host can send retrieved text to its model provider. Real HTML exports can contain messages, paths and filenames.

[Usage](docs/USAGE.md) · [Data sources](docs/DATA.md) · [Limitations](docs/LIMITS.md) · [Release notes](docs/RELEASE.md) · [Feedback](https://github.com/The-garden-of-sinner/token-trace/issues/new?template=first-use.yml)

## License

[MITNC-1.0](LICENSE) is a source-available license with an exclusion for Anthropic and related parties. See the license for the full terms.
