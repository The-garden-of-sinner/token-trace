"""Codex 单会话的异步执行证据。只读已配对的块，绝不求值工具参数。"""
import json
import re


_CELL = re.compile(r"Script running with cell ID ([\w.:-]{1,96})\r?\nWall time [\d.]+ seconds\r?\nOutput:\r?\n")
_DONE = re.compile(r"Script completed\r?\nWall time [\d.]+ seconds\r?\nOutput:\r?\n")
_FAILED = re.compile(r"Script failed\r?\nWall time [\d.]+ seconds\r?\n(?:Output:\r?\n)?")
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
    if text.startswith("[") and ('"input_text"' in text or "\\u" in text):
        items = _json(text)
        if (not isinstance(items, list) or not items or not all(
                isinstance(item, dict) and (
                    (item.get("type") == "input_text" and isinstance(item.get("text"), str))
                    or item.get("type") == "input_image"
                ) for item in items) or items[0].get("type") != "input_text"):
            return None, None, None
        text = items[0]["text"]
        parts = [item["text"] for item in items[1:] if item.get("type") == "input_text"]
    cell = _CELL.match(text)
    if cell:
        return ("cell_id", cell[1]), None, None
    if not parts or not _DONE.fullmatch(text):
        return None, None, None
    last_part = parts[-1]
    if '"chunk_id"' not in last_part and '"session"' not in last_part and "\\u" not in last_part:
        return None, None, None
    obj = _json(last_part)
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


# ---- 同步 exec / wait 的静态剥壳与字面命令提取（不改动上方异步配对状态机） ----
_STORE_RE = re.compile(r'\bstore\(\s*["\']([A-Za-z_$][\w$-]*)["\']\s*,\s*')
_LOAD_RE = re.compile(r'(?:eval\(\s*)?load\(\s*["\']([A-Za-z_$][\w$-]*)["\']\s*\)\s*\)?\s*\(\s*')
_EXEC_OPEN_RE = re.compile(r'\bexec_command\s*\(\s*\{')
_CMD_KEY_RE = re.compile(r'\bcmd\s*:\s*')
_LITERAL_SPECIAL = {
    "'": re.compile(r"['\\]"),
    '"': re.compile(r'["\\]'),
    "`": re.compile(r"[`\\]|\$\{"),
}
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "\n": ""}


def _js_literal(text, pos):
    """仅解静态字面量，普通字符按段复制，不求值模板插值或变量。"""
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    if pos >= n or text[pos] not in _LITERAL_SPECIAL:
        return None, pos
    quote, out, start = text[pos], [], pos + 1
    special = _LITERAL_SPECIAL[quote]
    while start < n:
        m = special.search(text, start)
        if not m:
            break
        i = m.start()
        out.append(text[start:i])
        if text[i] == quote:
            return "".join(out), i + 1
        if text[i] == "$":
            return None, i
        if i + 1 >= n:
            break
        nxt = text[i + 1]
        out.append(_ESCAPES.get(nxt, nxt))
        start = i + 2
    return None, pos


def _object_body(text, start):
    """start 指向 '{' 之后的位置，返回配对 '}' 之前的正文（跳过字符串内括号）。"""
    depth, i, n = 1, start, len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"', "`"):
            q = ch
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i]
        i += 1
    return text[start:min(n, start + 4000)]


def shell_wrappers(ctx):
    """从会话里 store('name', '...exec_command...') 的定义自举确认哪些 load 变量包装了 shell。"""
    names = set()
    for b in ctx:
        if b.get("k") != "tool_call" or b.get("tool") != "exec":
            continue
        t = b.get("t") or ""
        if "store(" not in t:
            continue
        for m in _STORE_RE.finditer(t):
            val, _ = _js_literal(t, m.end())
            if val and "exec_command" in val:
                names.add(m.group(1))
    return names


def commands_in(js_text, wrappers=()):
    """提取脚本中静态字面量的 shell 命令：exec_command({cmd}) 或已验证包装器的首个字面量参数。"""
    if "exec_command" not in js_text and (not wrappers or "load(" not in js_text):
        return []
    found = []
    for m in _EXEC_OPEN_RE.finditer(js_text):
        body = _object_body(js_text, m.end())[:6000]
        cm = _CMD_KEY_RE.search(body)
        if cm:
            val, _ = _js_literal(body, cm.end())
            if val and val.strip():
                found.append(val.strip())
    for m in _LOAD_RE.finditer(js_text):
        if m.group(1) in wrappers:
            val, _ = _js_literal(js_text, m.end())
            if val and val.strip():
                found.append(val.strip())
    return list(dict.fromkeys(found))


def unwrap_script(text):
    """剥开 exec/wait 的 JSON 包装与 exec_command 信封，返回可读文本、脚本状态和可信同步退出码。

    只有脚本正常结束、恰好返回一段带 chunk_id 的命令结果、无遗留后台 session 且 exit_code
    是真 int（非 bool）时，才给出 exit_code；伪造的裸 {"exit_code":0} 永远不作退出凭据。
    """
    parts = None
    if text.startswith("[") and ('"input_text"' in text or "\\u" in text):
        items = _json(text)
        if isinstance(items, list) and items:
            texts = [it["text"] for it in items if isinstance(it, dict) and it.get("type") == "input_text"
                     and isinstance(it.get("text"), str)]
            expected = sum(1 for it in items if isinstance(it, dict) and it.get("type") == "input_text")
            if texts and len(texts) == expected:
                parts = texts
    if parts is None:
        parts = [text]
    first = parts[0]
    done_m = _DONE.match(first)
    if done_m:
        state = "completed"
        body = parts[1:] if len(parts) > 1 else [first[done_m.end():]]
    elif first.startswith("Script failed"):
        state = "failed"
        fail_m = _FAILED.match(first)
        body = parts[1:] if len(parts) > 1 else [first[fail_m.end():] if fail_m else first]
    elif _CELL.match(first) or first.startswith("Script running"):
        state, body = "running", parts
    else:
        state, body = "other", parts
    clean, exits, busy = [], [], False
    for p in body:
        s = p.strip()
        if not s or s == "{}":
            continue
        obj = (_json(s) if (
            (s[:1] == "[" and s[1:].lstrip()[:1] == '"')
            or (s[:1] == "{" and ('"chunk_id"' in s or '"session"' in s or "\\u" in s)))
               else None)
        if isinstance(obj, list):
            # 自定义轮询包装器常把 (output, session_id, exit_code) 打成 JSON 数组。
            # 只取首段文本还原换行，不把数组元素直接认作原生退出码凭据。
            if obj and isinstance(obj[0], str):
                clean.append(obj[0])
                if len(obj) > 1 and type(obj[1]) is int:
                    busy = True
                continue
        if (isinstance(obj, dict) and isinstance(obj.get("chunk_id"), str) and obj["chunk_id"]
                and type(obj.get("wall_time_seconds")) in (int, float)
                and isinstance(obj.get("output"), str)):
            clean.append(obj["output"])
            code = obj.get("exit_code")
            if type(code) is int and obj.get("session_id") is None:
                exits.append(code)
            else:
                busy = True
            continue
        if isinstance(obj, dict) and set(obj) == {"session"} and type(obj.get("session")) is int:
            busy = True
            continue
        clean.append(p)
    code = exits[0] if (state == "completed" and len(exits) == 1 and not busy) else None
    return {"state": state, "text": "\n".join(x for x in clean if x),
            "exit_code": code, "busy": busy}
