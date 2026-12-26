"""Codex 单会话的异步执行证据。只读已配对的块，绝不求值工具参数。"""
import json
import re


_CELL = re.compile(r"Script running with cell ID ([\w.:-]{1,96})\r?\nWall time [\d.]+ seconds\r?\nOutput:\r?\n")
_DONE = re.compile(r"Script completed\r?\nWall time [\d.]+ seconds\r?\nOutput:\r?\n")
_PROCESS = re.compile(r"(?:Chunk ID: [^\r\n]*\r?\n)?Wall time: [^\r\n]*\r?\n"
                      r"Process (?:running with session ID (\d{1,18})|exited with code (-?\d{1,10}))\r?\n"
                      r"(?:Original token count: \d+\r?\n)?Output:(?:\r?\n|$)")
# 只接受独立的字面量轮询。变量、注释中的调用、多语句及回显的 JSON 都不能作退出凭据。
_POLL = re.compile(r'(?:\/\/ @exec: [^\n]*\n\s*)?text\(\s*await\s+tools\.write_stdin\(\s*'
                   r'\{([^{}]{1,512})\}\s*\)\s*\)\s*;?')


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _json(text):
    # 大图和超长日志不为配对做整块反序列化。超限时仍可通过原始块回查。
    if len(text) <= 262144:
        try:
            return json.loads(text, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            pass
    return None


def _poll(tool, text):
    """返回有类型的等待目标，脚本 cell 与进程 session 分开匹配。"""
    if tool == "exec":
        match = _POLL.fullmatch(text.strip())
        if not match:
            return None
        args = {}
        for part in match[1].rstrip().rstrip(",").split(","):
            key, _, value = part.partition(":")
            key, value = key.strip(), value.strip()
            if len(key) >= 2 and key[0] == key[-1] and key[0] in "\"'":
                key = key[1:-1]
            if key in args:
                return None
            if key == "chars" and value in ("''", '""'):
                args[key] = ""
            elif key in ("session_id", "yield_time_ms", "max_output_tokens") and re.fullmatch(r"[0-9]{1,18}", value):
                args[key] = int(value)
            else:
                return None
    else:
        args = _json(text)
        if not isinstance(args, dict):
            return None
        if tool == "wait":
            cell = args.get("cell_id")
            if isinstance(cell, str) and cell and not args.get("terminate"):
                return "cell_id", cell
            return None
    sid = args.get("session_id")
    if type(sid) is int and sid > 0 and args.get("chars") == "":
        return "session_id", sid
    return None


def _script(text, polling):
    """只认工具封装层的独立段。session 是脚本提供的线索，不能据此判定脚本成功。"""
    parts = []
    if text.startswith("["):
        items = _json(text)
        if not isinstance(items, list) or not items or not all(
                isinstance(item, dict) and item.get("type") == "input_text" and
                isinstance(item.get("text"), str) for item in items):
            return None, None, None
        text = items[0]["text"]
        parts = [item["text"] for item in items[1:]]
    cell = _CELL.match(text)
    if cell:
        return ("cell_id", cell[1]), None, None
    if not parts or not _DONE.fullmatch(text):
        return None, None, None
    obj = _json(parts[-1])
    if not isinstance(obj, dict):
        return None, None, None
    if set(obj) == {"session"} and type(obj["session"]) is int and obj["session"] > 0:
        # 多个返回的归属不明。允许一个普通进度片段加一个独立的 session 提示。
        if len(parts) == 1 or (len(parts) == 2 and not isinstance(_json(parts[0]), dict)):
            return ("session_hint", obj["session"]), None, None
    if (len(parts) == 1 and isinstance(obj.get("chunk_id"), str) and obj["chunk_id"]
            and type(obj.get("wall_time_seconds")) in (int, float) and isinstance(obj.get("output"), str)):
        sid, code = obj.get("session_id"), obj.get("exit_code")
        if type(sid) is int and sid > 0 and code is None:
            return ("session_id", sid), None, None
        if polling and type(code) is int and sid is None:
            return None, code, obj["output"]
    return None, None, None


def _receipt(tool, result, polling):
    if result is None:
        return None, None, None
    text = result["t"]
    if tool in ("exec", "wait"):
        return _script(text, polling)
    header = _PROCESS.match(text)
    if header and header[1]:
        return ("session_id", int(header[1])), None, None
    if not polling:
        return None, None, None
    code = result.get("exit_code")
    if code is None and header:
        code = int(header[2])
    return None, code, text[header.end():] if header else text


def executions(ctx):
    """按原始请求顺序连起启动和轮询。没有跨会话的任务表，不修改原始配对。

    返回 {启动块: (可公开的引用, 仅用于本次摘录的输出)}。同一编号在上一笔
    返回之前已被再次轮询或有多个来源时，保留歧义，不能借用后来一次的退出码。
    """
    active, runs, inflight = {}, {}, {}

    def conflict(root):
        run = runs[root][0]
        run.update(state="ambiguous", final_idx=None, exit_code=None)
        runs[root] = run, None

    for i, b in enumerate(ctx):
        if b["k"] != "tool_call":
            continue
        tool = b.get("tool", "")
        if tool not in ("exec", "wait", "exec_command", "write_stdin"):
            continue
        target = _poll(tool, b["t"]) if tool != "exec_command" else None
        j = b.get("result_idx")
        result = ctx[j] if j is not None else None
        step = {"idx": i, "result_idx": j, "link_basis": result.get("link_basis") if result else None}
        if target:
            # 请求与结果可能乱序。即使已看到第一条轮询的退出码，重叠轮询仍使它有歧义。
            if target in inflight and inflight[target][1] >= i:
                conflict(inflight[target][0])
                active[target] = None
                continue
            owner = active.pop(target, None)
            if not owner:
                continue
            root, via, process = owner
            run = runs[root][0]
            if run["state"] != "pending":
                continue
            if run["steps"][-1]["result_idx"] >= i:
                conflict(root)
                continue
            step["via"] = via
            run["steps"].append(step)
            inflight[target] = root, j if j is not None else len(ctx)
            if target[0] == "session_id":
                process = target[1]
        elif tool in ("exec", "exec_command"):
            root, process = i, None
            run = {"steps": [step], "state": "pending", "final_idx": None, "exit_code": None}
        else:
            continue

        key, code, output = _receipt(tool, result, process is not None)
        if key:
            via, value = key
            key = ("session_id" if via == "session_hint" else via, value)
            if ((key[0] == "cell_id" and target and target[0] == "cell_id" and target != key)
                    or (key[0] == "session_id" and process is not None and process != value)):
                conflict(root)
                continue
            if key in inflight and inflight[key][0] != root and inflight[key][1] >= i:
                conflict(inflight[key][0])
                active[key] = None
            if key in active:
                other = active[key]
                if other:
                    conflict(other[0])
                run["state"] = "ambiguous"
                active[key] = None
            else:
                active[key] = root, via, process
            runs[root] = run, None
        elif target:
            if type(code) is int:
                run.update(state="exited", final_idx=j, exit_code=code)
                runs[root] = run, output
            else:
                run["state"] = "unknown"
    return runs
