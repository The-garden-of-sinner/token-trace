"""只摘录可定位的历史消息与操作，保留执行结果与助手说法的区别。"""
import json
import re
from core.events import arguments, is_shell
from . import codex_runs, workbuddy_runs
from .retrieval import BadQuery, number, param


_PATCH_FILE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to):[ \t]*(.+)$", re.M)
_TEST = re.compile(r"\b(?:test|pytest|unittest|ctest|selftest|build|make|check|lint|vet|ci|coverage|mvn|cargo|go test)\b", re.I)
_FAILURE = re.compile(r"(?im)^[ \t]*(?:--- )?(?:FAIL(?:ED)?\b|ERROR\b|Traceback \(most recent call last\))"
                      r"|\b[1-9]\d* (?:failed|errors?)\b|^FAILED \(failures=")
_EXIT = re.compile(r"(?:(?:Process|Command) exited with code|Exit code:?)\s*(-?\d+)\.?\s*", re.I)
_PASS = re.compile(r"(?im)^(?:PASS\s*$|ok\s+\S+|.*?\b\d+ passed\b)")
# 只用于摘录排序，日志里的统计行不能决定执行状态。
_SUMMARY = re.compile(r"(?im)^[ \t=]*(?:Ran \d+ tests?\b|\d+ (?:passed|failed)\b|共\s*\d+\s*项检查|Tests?:\s*\d+)")
# 识别产生日志的命令。pytest --log-...、logs/ 路径和测试后的 | tail 都不改变来源。
_LOG_READER = re.compile(
    r"(?:^|[;\n]|&&|\|\|)\s*(?:\S*[/\\])?"
    r"(?:gh\s+run\s+view|git\s+log|(?:docker|kubectl)\s+logs|logs?|cat|tail|head|grep|rg|journalctl)"
    r"(?=\s|$)", re.I)


_BG_NOTICE = re.compile(r"^background job [^\s]+ \(.+\) finished \[status: ")
_INJECTED_PREFIXES = (
    "<",
    "# AGENTS.md instructions",
    "The TodoWrite tool hasn't been used recently.",
    "Available agent types for the Agent tool:",
)


def clean_user_text(text):
    """剥离 <user_query> 包裹并去除首尾空白。"""
    text = (text or "").strip()
    if text.startswith("<user_query>") and text.endswith("</user_query>"):
        text = text[len("<user_query>"):-len("</user_query>")].strip()
    return text


def is_injected_user(text):
    """识别平台注入到 user 角色的标签块或纯文本系统通知（保留真实 <user_query>）。"""
    body = clean_user_text(text)
    return (not body or body.startswith(_INJECTED_PREFIXES)
            or "<cb_summary>" in body or bool(_BG_NOTICE.match(body)))


def operation(b):
    tool = b.get("tool", "")
    if is_shell(tool):
        return "shell"
    if tool.casefold() in ("read", "read_file", "view_file", "open_file"):
        return "read"
    if tool.casefold() in ("write", "write_file", "edit", "edit_file", "multiedit", "apply_patch",
                           "replace_file_content", "multi_replace_file_content", "write_to_file"):
        return "write"
    return "other"


_FAST_PATH_TOOLS = frozenset((
    "write", "write_file", "edit", "edit_file",
    "replace_file_content", "write_to_file", "read", "read_file", "view_file",
))
_HEAD_PATH_RE = re.compile(
    r'^\s*\{\s*"(?:file_path|path|Path|filePath|notebook_path|TargetFile|AbsolutePath|target_file)"'
    r'\s*:\s*"((?:[^"\\]|\\.)*)"'
)


def paths(b):
    raw = b["t"]
    if len(raw) > 2048 and b.get("tool", "").casefold() in _FAST_PATH_TOOLS:
        m = _HEAD_PATH_RE.match(raw[:512])
        if m:
            try:
                val = json.loads('"' + m.group(1) + '"')
                if isinstance(val, str) and val.strip():
                    return [val.strip()]
            except ValueError:
                pass
    args = arguments(raw)
    files = [args.get(k) for k in ("file_path", "path", "Path", "filePath", "notebook_path", "TargetFile",
                                   "AbsolutePath", "target_file")]
    if b.get("tool") == "apply_patch":
        patch = args.get("patch") or args.get("input") or raw
        if isinstance(patch, str):
            files.extend(_PATCH_FILE.findall(patch))
    if b.get("src") == "antigravity" and not args and operation(b) in ("read", "write"):
        files.append(raw)
    return list(dict.fromkeys(x.strip() for x in files if isinstance(x, str) and x.strip()))


def _shell_exit(text, reading_log):
    """只读终端包装器的连续头部，遇到输出正文即停。"""
    lines = text[:256].splitlines()
    for i, line in enumerate(lines):
        if line.startswith(("Chunk ID:", "Wall time:")):
            continue
        match = _EXIT.fullmatch(line)
        # 查看日志时，首行裸露的 Exit code 也可能来自日志本身。
        if match and (not reading_log or i or (len(lines) > 1 and lines[1].startswith("Wall time:"))):
            return int(match.group(1))
        break
    return None


def _failure_match(text):
    """长日志先用必要子串排除不可能命中的正文，再按原规则判断。"""
    if len(text) > 1024:
        low = text.lower()
        if "fa" not in low and "error" not in low and "traceback" not in low:
            return None
    return _FAILURE.search(text)


def has_failure(text):
    return bool(_failure_match(text))


def outcome(b, result, cmd):
    if result is None:
        return "unknown", "none", None
    code = result.get("exit_code")
    text = result["t"]
    reading_log = code is None and _LOG_READER.search(cmd)
    if code is None and is_shell(b.get("tool")):
        code = _shell_exit(text, reading_log)
    if code is not None:
        return ("ok" if code == 0 else "failed"), "exit_code", code
    if result.get("tool_status") in ("incomplete", "error", "failed", "invalid", "canceled", "cancelled"):
        return "failed", "tool_status", None
    if result.get("tool_ok"):
        return "ok", "tool_ok", None
    if cmd and not reading_log and _TEST.search(cmd):
        if has_failure(text):
            return "failed", "heuristic", None
        if _PASS.search(text):
            return "ok", "heuristic", None
    return "unknown", "none", None


def actions(s, ctx):
    """一个工具参数块对应一项操作。结果缺失也保留请求，不能推断执行成功。"""
    for row, _ in action_evidence(s, ctx):
        yield row


def action_evidence(s, ctx, *, newest_first=False, unwrap=False):
    """最终进程输出只供搜索和摘录，不能把整段正文放进操作元数据。"""
    sid = s["id"]
    adapter = {"codex": codex_runs, "workbuddy": workbuddy_runs}.get(s["src"])
    runs = adapter.executions(ctx) if adapter else {}
    chain_polls = {step["idx"] for run, _ in runs.values() for step in run["steps"][1:]}
    codex_wraps = codex_runs.shell_wrappers(ctx) if s["src"] == "codex" else set()
    order = range(len(ctx) - 1, -1, -1) if newest_first else range(len(ctx))
    for i in order:
        b = ctx[i]
        if b["k"] != "tool_call":
            continue
        j = b.get("result_idx")
        result = ctx[j] if j is not None else None
        op = operation(b)
        cmd = b["c"] if op == "shell" else ""
        files = paths(b) if op != "shell" else []
        run, output = runs.get(i, (None, None))
        if run and run["state"] == "reported":
            status = run["reported_status"]
            basis, code = ("heuristic" if status != "unknown" else "none"), None
        elif run and op == "shell":
            # 直接启动的进程才代表这条 Shell 命令。运行中输出不能用于推断通过。
            code = run["exit_code"]
            status, basis = ("unknown", "none") if code is None else (
                "ok" if code == 0 else "failed", "exit_code")
        else:
            if s["src"] == "workbuddy" and b.get("tool") == "Bash" and result and result.get("exit_code") is None:
                result = dict(result, exit_code=workbuddy_runs.foreground(result["t"]))
            if op == "shell" and not cmd and s["src"] == "antigravity":
                args = arguments(b["t"])
                for key in ("CommandLine", "command", "cmd"):
                    if isinstance(args.get(key), str) and args[key].strip():
                        cmd = args[key]
                        break
            status, basis, code = outcome(b, result, cmd)
        # Codex 单步同步 exec 结账：只接没有后续轮询（steps 恰为 1）且脚本已完成的块，
        # 摘掉卡在 pending 的伪异步标记；多步轮询链保持 codex_runs 的原判定不动。
        if s["src"] == "codex" and b.get("tool") in ("exec", "wait") and result is not None:
            single_pending = run is None or (run["state"] == "pending" and len(run["steps"]) == 1)
            need_unwrap = unwrap or single_pending
            if need_unwrap:
                info = codex_runs.unwrap_script(result["t"])
                if unwrap and output is None:
                    output = info["text"]
                if info["state"] in ("completed", "failed") and single_pending:
                    cmds = (codex_runs.commands_in(b["t"], codex_wraps)
                            if b.get("tool") == "exec" else [])
                    if b.get("tool") == "exec" and len(cmds) == 1:
                        op, cmd = "shell", cmds[0]
                        files = []
                        if info["state"] == "failed":
                            status, basis, code = "failed", "heuristic", None
                        elif info["exit_code"] is not None:
                            code = info["exit_code"]
                            status, basis = ("ok" if code == 0 else "failed"), "exit_code"
                        else:
                            status, basis, code = outcome({"tool": "exec", "t": info["text"]},
                                                         {"t": info["text"]}, cmd)
                        run = None
                    elif info["state"] == "failed":
                        status, basis, code = "failed", "heuristic", None
                        if run is not None and run["state"] == "pending" and not info["busy"]:
                            run = None
                    elif b.get("tool") == "exec" and run is not None and run["state"] == "pending" and not info["busy"]:
                        run = None
                        status, basis, code = "unknown", "none", None
        row = {"sid": sid, "src": s["src"], "idx": i, "seq": b.get("seq"), "ts": b.get("ts"),
               "tool": b.get("tool", ""), "operation": op, "command": cmd, "files": files,
               "result_idx": j, "link_basis": result.get("link_basis") if result else None,
               "status": status, "status_basis": basis, "exit_code": code,
               "result_chars": result["n"] if result else None}
        if b.get("running_result"):
            row["running_result"] = True
        if result and result.get("tool_status"):
            row["tool_status"] = result["tool_status"]
        if result and result.get("tool_error_code"):
            row["tool_error_code"] = result["tool_error_code"]
        if i in chain_polls:
            row["poll_step"] = True
        if run:
            row["execution"] = run
        yield row, output


def excerpt(text, n):
    if len(text) <= n:
        return text
    if n < 6:
        return text[:n]
    head = (n - 3) * 2 // 3
    return text[:head] + " … " + text[-(n-3-head):]


def evidence(text, n, *, tail=False):
    if len(text) <= n:
        return text
    match = _failure_match(text)
    if not match:
        if not tail or n == 0:
            return excerpt(text, n)
        # 进度点和收尾日志可能比测试结果长得多。截断时从末次统计行开始。
        last = None
        for summary in _SUMMARY.finditer(text):
            last = summary
        if last is None:
            return text[-n:]
        # unittest 的 OK / skipped 可能在统计行之后，连同相邻两行一起保留。
        return "\n".join(text[last.start():last.start()+n].splitlines()[:3])
    # 短窗口从失败行开始，长窗口可保留前置上下文。
    start = max(0, min(match.start() - max(0, n - 100) // 3, len(text) - n))
    return text[start:start+n]


def _operation_text(label, result, n, *, tail=False):
    if not result or n < 4:
        return excerpt(label, n)
    # 防止原先的二次首尾截取把日志中段的唯一失败行再次裁掉。
    left = min(len(label), max(n // 2, n - 1 - len(result)))
    return excerpt(label, left) + "\n" + evidence(result, n - left - 1, tail=tail)


def _allocate(lengths, budget):
    """平均分配，短条目先结清，余额继续分给被截断的条目。"""
    allocation = [0] * len(lengths)
    order = sorted(range(len(lengths)), key=lengths.__getitem__)
    for index, i in enumerate(order):
        take = min(lengths[i], budget // (len(order) - index))
        allocation[i] = take
        budget -= take
    return allocation


def _row(sid, idx, b, text):
    row = {"idx": idx, "ts": b.get("ts"), "kind": b["k"], "text": text,
           "url": "/api/s/%s/blocks/%d" % (sid, idx)}
    for key in ("origin", "seq", "turn", "tool", "result_idx", "request_idx"):
        if b.get(key) is not None:
            row[key] = b[key]
    return row


def coverage(s):
    # 缺 src 或 src 为空/None 的旧会话沿用 views.py 原默认 workbuddy，避免误判为 unknown。
    return {"workbuddy": "visible_range", "dsh": "visible_range", "opencode": "visible_range",
            "codex": "markers", "antigravity": "inferred"}.get(s.get("src") or "workbuddy", "unknown")


def timeline(host, d, q):
    ctx, sid = d["ctx"], d["s"]["id"]
    budget = number(q, "budget_chars", 6000, 100, 100000)
    limit = number(q, "limit", 20, 1, 100)
    kinds = {x.strip() for x in param(q, "kind").split(",") if x.strip()}
    if not kinds.issubset(host.TYPES):
        raise BadQuery("unknown block kind")
    if "around" in q and "after_idx" in q:
        raise BadQuery("around and after_idx cannot be combined")
    if "around" in q:
        center = number(q, "around", 0, 0, 100000000)
        if center >= len(ctx):
            raise KeyError(center)
        lo = max(0, center - number(q, "before", 5, 0, 49))
        hi = min(len(ctx), center + number(q, "after", 8, 0, 49) + 1)
    elif "after_idx" in q:
        lo = number(q, "after_idx", -1, -1, 100000000) + 1
        hi = len(ctx)
        if lo > hi:
            raise BadQuery("after_idx is beyond this snapshot")
    else:
        lo, hi = 0, len(ctx)
    ids = [i for i in range(lo, hi) if not kinds or ctx[i]["k"] in kinds]
    has_more = False
    if "around" not in q:
        if "after_idx" in q:
            has_more = len(ids) > limit
            ids = ids[:limit]
            if has_more:
                hi = ids[-1] + 1
        else:
            ids = ids[-limit:]
            if ids:
                lo = ids[0]
    rows = []
    for i, size in zip(ids, _allocate([ctx[i]["n"] for i in ids], budget)):
        b = ctx[i]
        row = _row(sid, i, b, excerpt(b["t"], size))
        row.update(chars=b["n"], truncated=size < b["n"])
        rows.append(row)
    markers = [cp["at"] for cp in d["compacts"] if lo <= cp["at"] < hi]
    return host.env(rows, sid=sid, total_blocks=len(ctx), next_after_idx=hi - 1,
                    has_more=has_more, compaction_boundaries=markers,
                    coverage=coverage(d["s"]), budget_chars=budget, ts_unit="unix_ms")


def _flag(q, name, default):
    raw = param(q, name).lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes"):
        return True
    if raw in ("0", "false", "no"):
        return False
    raise BadQuery("%s must be 0 or 1" % name)


def brief(host, d, q):
    last = number(q, "last", 5, 1, 20)
    budget = number(q, "budget_chars", 4000, 100, 100000)
    actions_on = _flag(q, "actions", True)
    bg_on = _flag(q, "background", True)
    per_turn = _flag(q, "per_turn", False)
    raw_kind = param(q, "kind")
    if raw_kind:
        kinds = {x.strip() for x in raw_kind.split(",") if x.strip()}
        if not kinds or not kinds.issubset({"user", "assistant"}):
            raise BadQuery("kind expects user and/or assistant")
    else:
        kinds = {"user", "assistant"}
    ctx, s = d["ctx"], d["s"]
    sid = s["id"]
    users = [i for i, b in enumerate(ctx) if b["k"] == "user"
             and b.get("origin") not in ("compact", "injected", "task")
             and not is_injected_user(b["t"])]
    replies = [i for i, b in enumerate(ctx) if b["k"] == "assistant" and b["t"]]
    if per_turn:
        last_by_turn = {}
        replies_pick = []
        for i in replies:
            turn = ctx[i].get("turn")
            if turn:
                last_by_turn[turn] = i
            else:
                replies_pick.append(i)
        replies_pick = sorted(replies_pick + list(last_by_turn.values()))
    else:
        replies_pick = replies
    selected = set()
    if "user" in kinds:
        selected.update(users[-last:])
    if "assistant" in kinds:
        selected.update(replies_pick[-last:])
    dialogue = [_row(sid, i, ctx[i], ctx[i]["t"]) for i in sorted(selected)]
    if bg_on:
        earlier = set(users[:1])
        earlier.update([i for i, b in enumerate(ctx) if b.get("origin") == "compact"][-1:])
        background = [_row(sid, i, ctx[i], ctx[i]["t"]) for i in sorted(earlier - selected)]
    else:
        background = []
    # 预留最近的文件操作及验证记录。即使末尾只有 git status/log，也能看到此前的 CI 失败。
    records, texts = [], {}
    if actions_on:
        changes, checks, recent = [], [], []
        polls = set()
        for a, final in action_evidence(s, ctx):
            if a["idx"] in polls:
                continue
            if final is not None:
                polls.update(step["idx"] for step in a["execution"]["steps"][1:])
            cmd = a["command"]
            if a["operation"] == "write":
                changes.append((a, final))
            elif ((cmd and (_TEST.search(cmd) or "gh run" in cmd or a["status"] == "failed"))
                  or (final is not None and (a["execution"]["exit_code"] or _SUMMARY.search(final)
                                             or has_failure(final)))):
                checks.append((a, final))
            else:
                recent.append((a, final))

        # 慢测试可能比后发的任务更晚返回。
        def completed_at(pair):
            a = pair[0]
            return a.get("execution", {}).get("final_idx") or a["idx"]

        chosen = (changes[-last:] + sorted(checks, key=completed_at)[-last:]
                  + sorted(recent, key=completed_at)[-2:])
        for a, final in sorted(chosen, key=lambda x: x[0]["idx"]):
            i, j = a["idx"], a["result_idx"]
            msg = a["command"] or ", ".join(a["files"]) or a["tool"]
            result = final if final is not None else (ctx[j]["t"] if j is not None else "")
            texts[i] = msg, result
            text = _operation_text(msg, result, 760, tail=final is not None)
            row = _row(sid, i, ctx[i], text)
            if "execution" in a:
                row["execution"] = a["execution"]
            row.update(operation=a["operation"], status=a["status"], status_basis=a["status_basis"],
                       link_basis=a["link_basis"], result_has_failure=has_failure(result),
                       truncated=len(text) < len(msg) + len(result) + bool(result))
            records.append(row)
    groups = (dialogue, records, background)
    lengths = [sum(len(item["text"]) for item in group) for group in groups]
    allocations = [min(size, budget * weight // 100) for size, weight in zip(lengths, (50, 35, 15))]
    free = budget - sum(allocations)
    for i, group in enumerate(groups):
        extra = min(free, lengths[i] - allocations[i])
        free -= extra
        sizes = _allocate([len(item["text"]) for item in group], allocations[i] + extra)
        for item, n in zip(group, sizes):
            item["truncated"] = item.get("truncated", False) or n < len(item["text"])
            if group is records:
                item["text"] = _operation_text(*texts[item["idx"]], n,
                                               tail=item.get("execution", {}).get("final_idx") is not None)
            else:
                item["text"] = excerpt(item["text"], n)
    used = sum(len(item["text"]) for group in groups for item in group)
    extra_meta = {"actions_included": actions_on, "background_included": bg_on, "per_turn": per_turn}
    if raw_kind:
        extra_meta["kinds"] = sorted(kinds)
    return host.env({"sid": sid, "src": s["src"], "title": s["title"], "ws": s["ws"],
                     "dialogue": dialogue, "actions": records, "background": background},
                    budget_chars=budget, used_chars=used, ts_unit="unix_ms", last=last,
                    user_count=len(users), reply_count=len(replies),
                    truncated_rows=sum(r["truncated"] for group in groups for r in group),
                    last_idx=len(ctx)-1, last_seq=len(d["calls"]), coverage=coverage(s),
                    last_compaction=d["compacts"][-1]["at"] if d["compacts"] else None,
                    tool_results=any(b["k"] == "tool_result" for b in ctx), **extra_meta)
