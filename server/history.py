"""只摘录可定位的历史消息与操作，保留执行结果与助手说法的区别。"""
import re
from core.events import arguments, is_shell
from .retrieval import BadQuery, number, param


_PATCH_FILE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to):[ \t]*(.+)$", re.M)
_TEST = re.compile(r"\b(?:test|pytest|unittest|ctest|selftest|build|make|check|lint|vet|ci|coverage|mvn|cargo|go test)\b", re.I)
_FAILURE = re.compile(r"(?im)^[ \t]*(?:--- )?(?:FAIL(?:ED)?\b|ERROR\b|Traceback \(most recent call last\))"
                      r"|\b[1-9]\d* (?:failed|errors?)\b|^FAILED \(failures=")
_EXIT = re.compile(r"(?:Process exited with code|Exit code:)\s*(-?\d+)\s*", re.I)
_PASS = re.compile(r"(?im)^(?:PASS\s*$|ok\s+\S+|.*?\b\d+ passed\b)")
# 识别产生日志的命令。pytest --log-...、logs/ 路径和测试后的 | tail 都不改变来源。
_LOG_READER = re.compile(
    r"(?:^|[;\n]|&&|\|\|)\s*(?:\S*[/\\])?"
    r"(?:gh\s+run\s+view|git\s+log|(?:docker|kubectl)\s+logs|logs?|cat|tail|head|grep|rg|journalctl)"
    r"(?=\s|$)", re.I)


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


def paths(b):
    args = arguments(b["t"])
    files = [args.get(k) for k in ("file_path", "path", "filePath", "notebook_path", "TargetFile",
                                   "AbsolutePath", "target_file")]
    if b.get("tool") == "apply_patch":
        patch = args.get("patch") or args.get("input") or b["t"]
        if isinstance(patch, str):
            files.extend(_PATCH_FILE.findall(patch))
    if b.get("src") == "antigravity" and not args and operation(b) in ("read", "write"):
        files.append(b["t"])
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
    if cmd and not reading_log and _TEST.search(cmd):
        if _FAILURE.search(text):
            return "failed", "heuristic", None
        if _PASS.search(text):
            return "ok", "heuristic", None
    return "unknown", "none", None


def actions(s, ctx):
    """一个工具参数块对应一项操作。结果缺失也保留请求，不能推断执行成功。"""
    sid = s["id"]
    for i, b in enumerate(ctx):
        if b["k"] != "tool_call":
            continue
        j = b.get("result_idx")
        result = ctx[j] if j is not None else None
        op = operation(b)
        cmd = b["c"] if op == "shell" else ""
        files = paths(b) if op != "shell" else []
        status, basis, code = outcome(b, result, cmd)
        yield {"sid": sid, "src": s["src"], "idx": i, "seq": b.get("seq"), "ts": b.get("ts"),
               "tool": b.get("tool", ""), "operation": op, "command": cmd, "files": files,
               "result_idx": j, "link_basis": result.get("link_basis") if result else None,
               "status": status, "status_basis": basis, "exit_code": code,
               "result_chars": result["n"] if result else None}


def excerpt(text, n):
    if len(text) <= n:
        return text
    if n < 6:
        return text[:n]
    head = (n - 3) * 2 // 3
    return text[:head] + " … " + text[-(n-3-head):]


def evidence(text, n):
    if len(text) <= n:
        return text
    match = _FAILURE.search(text)
    if not match:
        return excerpt(text, n)
    # 短窗口从失败行开始，长窗口可保留前置上下文。
    start = max(0, min(match.start() - max(0, n - 100) // 3, len(text) - n))
    return text[start:start+n]


def _operation_text(label, result, n):
    if not result or n < 4:
        return excerpt(label, n)
    # 防止原先的二次首尾截取把日志中段的唯一失败行再次裁掉。
    left = min(len(label), max(n // 2, n - 1 - len(result)))
    return excerpt(label, left) + "\n" + evidence(result, n - left - 1)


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
    return {"workbuddy": "visible_range", "codex": "markers"}.get(s["src"], "unknown")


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


def brief(host, d, q):
    last = number(q, "last", 5, 1, 20)
    budget = number(q, "budget_chars", 4000, 100, 100000)
    ctx, s = d["ctx"], d["s"]
    sid = s["id"]
    users = [i for i, b in enumerate(ctx) if b["k"] == "user"
             and b.get("origin") not in ("compact", "injected", "task")]
    replies = [i for i, b in enumerate(ctx) if b["k"] == "assistant" and b["t"]]
    selected = set(users[-last:] + replies[-last:])
    dialogue = [_row(sid, i, ctx[i], ctx[i]["t"]) for i in sorted(selected)]
    earlier = set(users[:1])
    earlier.update([i for i, b in enumerate(ctx) if b.get("origin") == "compact"][-1:])
    background = [_row(sid, i, ctx[i], ctx[i]["t"]) for i in sorted(earlier - selected)]
    # 预留最近的文件操作及验证记录。即使末尾只有 git status/log，也能看到此前的 CI 失败。
    changes, checks, recent = [], [], []
    for a in actions(s, ctx):
        cmd = a["command"]
        if a["operation"] == "write":
            changes.append(a)
        elif cmd and (_TEST.search(cmd) or "gh run" in cmd or a["status"] == "failed"):
            checks.append(a)
        else:
            recent.append(a)
    chosen = changes[-last:] + checks[-last:] + recent[-2:]
    records, texts = [], {}
    for a in sorted(chosen, key=lambda x: x["idx"]):
        i, j = a["idx"], a["result_idx"]
        msg = a["command"] or ", ".join(a["files"]) or a["tool"]
        result = ctx[j]["t"] if j is not None else ""
        texts[i] = msg, result
        text = _operation_text(msg, result, 760)
        row = _row(sid, i, ctx[i], text)
        row.update(operation=a["operation"], status=a["status"], status_basis=a["status_basis"],
                   link_basis=a["link_basis"], result_has_failure=bool(_FAILURE.search(result)),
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
                item["text"] = _operation_text(*texts[item["idx"]], n)
            else:
                item["text"] = excerpt(item["text"], n)
    return host.env({"sid": sid, "src": s["src"], "title": s["title"], "ws": s["ws"],
                     "dialogue": dialogue, "actions": records, "background": background},
                    budget_chars=budget, used_chars=budget-free, ts_unit="unix_ms",
                    last_idx=len(ctx)-1, last_seq=len(d["calls"]), coverage=coverage(s),
                    last_compaction=d["compacts"][-1]["at"] if d["compacts"] else None,
                    tool_results=any(b["k"] == "tool_result" for b in ctx))
