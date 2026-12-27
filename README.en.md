# Token Trace

[简体中文](README.md) · [Download the latest release](https://github.com/The-garden-of-sinner/token-trace/releases/latest) · [Try the demo](#try-the-demo) · [Install](#install) · [CLI](#query-your-sessions) · [API](docs/API.md)

**Pick up a coding task in another agent.** Find the last edit, check the test output, and see which tool results kept taking up context. Follow each finding back to the original message on your machine.

Token Trace reads local history from **WorkBuddy, Codex, ZCode, DeepSeek Harness, and Antigravity**. It runs on Python 3.8+ with no pip packages. The web UI works without JavaScript. The optional disk index is off by default.

## Try the demo

**WorkBuddy fixed a race condition. Can Codex tell you it's safe to ship?**

**Try it without installing anything.** Choose the [English exercise](docs/demo-handoff.en.html) or [Chinese exercise](docs/demo-handoff.html). Use GitHub's [download button](https://docs.github.com/en/repositories/working-with-files/using-files/downloading-files-from-github#downloading-a-single-file) at the top right of the file and open the saved HTML in your browser. The 11 KB file works offline with fictional records.

With uv and Git, run this from any directory. uv downloads and caches the v2.3.0 source and its environment. The demo uses a fictional checkout service and never reads your sessions.

```bash
uvx --from git+https://github.com/The-garden-of-sinner/token-trace@v2.3.0 tt demo --lang en
```

Or try it right here. Would you rerun the tests or check which commit CI tested first?

| Request → result | Action | Evidence |
| --- | --- | --- |
| #54 → #55 | Run the concurrency test | `TestBatchGetConcurrent` failed |
| #57 → #58 | Edit `internal/cache/lru.go` | A diff was recorded |
| #62 → #63 | Run `go test ./... -race -count=1` | Local output indicates a pass |
| #72 → #73 | Read the CI log | The log still contains a failure |

<details>
<summary><strong>Inspect the evidence and decide what to verify next</strong></summary>

Check the commit first. Block 63 shows a local pass. Block 73 alone cannot tell you whether CI tested the fix.

Block 55 shows why the original test failed.

```text
--- FAIL: TestBatchGetConcurrent (0.12s)
    lru_test.go:118: expected single loader call, got 37
```

Block 73 contains a failure from CI run 18427. Check which commit that run tested before reporting that the fix passed CI. A failure inside a log also tells you nothing about the exit code of the command that read it.

**What did the user ask for before compaction?** The handoff points to two requests around block 60. Use `tt demo --block 53` to see the request to coalesce concurrent cache misses and fix the race. Block 61 asks for unit tests and a full test run. Check the command at 62 and its local output at 63 before interpreting the CI log at 73.

The same session contained a large log at block 3. It accounted for **75.2%** of the estimated volume of Bash results carried into subsequent calls with recorded input usage. This helps you choose which output to inspect first. Actual costs depend on caching and pricing.

![A 3,440-token log was carried into 16 calls for an estimated 55,040 token × calls](docs/demo-carry.en.svg)

</details>

On [15 fixed tasks](scripts/benchmark_handoff.py), `handoff` cited every required block in 15 cases, `brief` in 13, and the last five messages in 6. These development fixtures measure citation coverage. They do not predict the success rate on new tasks.

**How far did you get?** [Share a blocker or a step you could skip](https://github.com/The-garden-of-sinner/token-trace/issues/new?template=first-use.yml). Issues are public. Please leave out real sessions, screenshots, logs and paths.

**Already have the source?** Run these offline with Python 3.8+ from the repository root. The original sample messages keep their language.

```bash
python3 -B core/cli.py demo --lang en
python3 -B core/cli.py demo --handoff --lang en
python3 -B core/cli.py demo --relay --lang en
python3 -B core/cli.py demo --block 55
```

**Prefer a hands-on exercise?** Run `python3 -B core/cli.py demo --html handoff.html --lang en` from this checkout and open the file in a browser. Inspect the logs, pick your next check and see what happens when a user intervenes. The self-contained file uses fictional data and works offline. The v2.3.0 release predates this exercise.

**What if the user asks to pause deployment?** Try three timings in the relay demo. An update before delivery stops the sender. After delivery, verification stops on the user's turn if it comes first. If the receipt comes first, the next read still picks up the pause request. You still need to check which commit CI tested.

On Windows use `py -3 -B core/cli.py demo --lang en`. The handoff demo is available from v2.3.0. Use this checkout or a v2.3.1 build for the relay demo.

The English handoff identifies the open check at blocks 72 and 73. To read the original log, run `python3 -B core/cli.py demo --block 73`.

### Hand off a task

Run these commands from your project with the CLI installed from **this checkout**. Replace `SID` with an ID from the candidate list. With one match you get the handoff immediately.

```bash
tt handoff --here --lang en
tt handoff SID --lang en
```

The report separates completed work, past failures and open checks. Use `tt around SID BLOCK` to verify a citation. English labels are generated locally. The original messages, JSON and HTTP API stay unchanged. The **v2.3.0 release** supports `tt handoff --here` without the language option. Its labels are in Chinese.

Open **工作交接** on a session page to preview the handoff, follow the original block links, and copy the text manually. Check the session ID and file names before sharing.

For an optional [read-only MCP connection](docs/USAGE.md#只读-mcp-接入), configure your stdio client to launch `tt mcp --demo`. To expose a real handoff and usage findings, pin one session at startup with `tt mcp --sid SID`. Only connect a client you trust with that summary.

### Wait for another agent's turn

With the **v2.3.1** CLI and server, run `tt wait SID --reply --json` once from your background task. Replace `SID` with a full session ID from `tt sessions --here`. If you already sent the request, use this command as written. To watch for a future request, start with `--next` before sending it. This skips any turn already visible on the first read. The result identifies the target turn, its status, the recorded end time and, when available, the final reply. Without `--reply`, the command omits message text.

The default timeout is 1,800 seconds. Only a confirmed `completed` turn exits with code 0. Codex and DeepSeek Harness can provide explicit turn events. On sources with weaker evidence, `--allow-idle 120` can return a tentative `idle` result (exit 5) with no confirmed end time. A completed turn can still report a failed test. The v2.3.0 release lacks this command. [Usage and exit codes](docs/USAGE.md#等待一轮工作结束)

For resumed Codex sessions, Token Trace checks native turn events across files and keeps citations scoped to the file they came from. A child thread finishing under the same session ID cannot complete the root turn. If a short wait times out with `meta.wait_cursor`, run `tt wait SID --cursor CURSOR --reply --json` to keep the original target, even if several turns finished in the meantime. Opt in to status-only MCP waits with `tt mcp --sid SID --with-wait`. The extra `tt_wait` tool cannot send prompts or return reply text.

To receive subsequent turns in order, pass the terminal result’s `meta.next_cursor` to `--cursor`. To verify a delivery, `tt relay` checks the first new Codex turn for the agreed receipt. The host handles sending the message and starting the turn.

[Field report (Chinese)](docs/RELAY.md#真实案例) · WorkBuddy received a response, yet the conversation stalled. We tested one authorized wake-up, then used that channel to fix the date filter. We checked 14 groups of daily totals against the public index. To reproduce the comparison, select the same start and end date and choose **仅公开** (public only). The default home page includes private usage.

## Install

Install Python 3.8 or later first.

For a one-off preview from this checkout, run `uvx --offline --no-cache --from . tt demo --handoff`. To use the command from other projects, choose `uv tool install --offline .` or `pipx install .` in the repository root. Both install only the `tt` command. Use a single installation method to avoid conflicting launchers. The dot refers to your local checkout. No registry package is required.

- **Windows** · Download [TokenTrace.bat](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat) and double-click it. This installs the app under `%LOCALAPPDATA%\TokenTrace` and updates your shortcuts and user PATH. Open a new terminal to use `tt`. To upgrade, double-click the new file.
- **Debian / Ubuntu** · Download [token-trace_all.deb](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb), run `sudo dpkg -i ./token-trace_all.deb`, then run `token-trace`.
- **From source** · Run `./start.sh` on Linux, `.\windows\start.cmd` on Windows, or `python3 -B trace_server.py` for a foreground server. Substitute `python3 -B core/cli.py` for `tt` when using the source tree.

The default address is `http://127.0.0.1:8765/`. Queries reuse a running service or start one in the background without opening a browser. After upgrading, start the app once using the new launcher to switch services. By default, it stops after ten hours of inactivity.

## Query your sessions

Run `tt sessions --here` from a project directory. If nothing matches, try `tt sessions`. Replace `SID` with the complete session ID, including any platform prefix.

```bash
tt sessions --here
tt brief SID --budget 1200
tt commands --sid SID --failed
tt actions --here --file lru.go
tt search "singleflight" --here --group
tt around SID 54
tt timeline SID --after-idx 54
tt carry --sid SID
tt waste --sid SID
tt tree SID
```

Use `--json` for structured output. `actions`, `commands` and `waste` inspect the 12 most recent matching sessions by default. Use `--max-sessions 0` to scan every match. The current web interface and most CLI labels are in Chinese.

### Give your agent access

Install [SKILL.md](skills/token-trace/SKILL.md) in the agent's skills directory, for example `~/.codex/skills/token-trace/SKILL.md` for Codex. You can also download the skill from the running service at `/skill`. Here's a sample request.

> Use tt to find the WorkBuddy session that changed the cache in this project. Check the last edit, local tests and CI logs. Cite the block numbers and list anything still unverified. Don't edit files yet.

The [API guide](docs/API.md) covers `GET /api/sessions`, `GET /api/s/<sid>/brief` and `GET /api/actions`. The [v2.3.0 build](docs/API.md#按证据交接) adds `GET /api/handoff?ws=<directory>` and `GET /api/s/<sid>/handoff`. Check `data.endpoints` in `GET /api/schema` to see which routes the running server supports.

With v2.3.0, `tt waste --here --priority` groups overlapping findings by block and shows where to verify each one. Use `tt compare --here --days 7` to compare input, cache misses, and retries against the previous seven days. A lower total can also reflect a lighter workload.

## What the numbers mean

| Source | Default location | Coverage |
| --- | --- | --- |
| WorkBuddy | `~/.workbuddy/projects/` and `workbuddy.db` | Calls, recorded credits, context blocks and compaction boundaries |
| Codex | `~/.codex/sessions/` and `archived_sessions/` | Usage, tools, resumed sessions and compaction markers |
| ZCode | `~/.zcode/cli/db/db.sqlite` | Per-call model usage and tool results |
| DeepSeek Harness | `~/.dsh/sessions/` | Compressed event streams and messages |
| Antigravity | `~/.gemini/antigravity/conversations/` and `brain/` | Model telemetry and available transcript events |

Compressed logs need a supported zstd decoder. Some sources omit results or the exact context retained after compaction. Token counts for individual blocks, estimated costs and possible repeated work should be checked against the source records. Only WorkBuddy provides recorded credits.

![Local session index with five sources and a workspace filter](docs/demo.png)

## Privacy

The service reads local logs without modifying them. By default it listens on loopback with no token. Set `TRACE_TOKEN` to require authentication. Sessions marked private are excluded from agent queries and the public API. Disabling privacy requires the local privacy password.

Giving an agent access to a transcript can send excerpts to its model provider. Review what you share. In source builds, the session page offers a preview and SVG download containing only numeric usage and fixed labels. A standalone HTML export can include original messages.

## License

[MITNC-1.0](LICENSE) is a source-available license with an exclusion for Anthropic and related parties. See the license for the full terms.
