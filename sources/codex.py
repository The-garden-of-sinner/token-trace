#!/usr/bin/env python3
"""Codex CLI 数据源，只读。

主源：~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl[.zst]
  session_meta       会话元数据（session_id / cwd / cli_version / model_provider）
  turn_context       本轮模型名（可能多次，取最近一次）
  token_usage_record 新版逐次调用用量：usage 就是本次增量，**不要差分**
  event_msg/token_count
                     老版累计量，没有逐次记录时才回退做差分（本机无正样本）
  response_item      message / function_call(_output) / reasoning，用来还原 ctx

设计要点：
- `.zst` 走 `sources/_zstd.py`（ctypes 直连系统 libzstd，跨平台、支持多帧），
  不引入第三方包；库和命令行都不可用时只跳过 .zst 文件，不影响 .jsonl；
- 逐条 token_usage_record 的 usage 直接当单次增量（实测 5 个会话
  sum(usage) == max(total)，差分只会重复计数）；
- 逐次 usage 写在响应之后。详情和深索引以本次首条回复/工具调用之前的块作为输入，
  对齐本批工具与输出。压缩事件只作标记，不伪造替换后的上下文。
"""
import collections
import glob
import hashlib
import io
import json
import os
import re
import time

try:                                  # 作为包导入（gen_trace / trace_server）
    from ._zstd import iter_lines as _zlines
except ImportError:                   # 直接运行本文件自测
    from _zstd import iter_lines as _zlines

try:
    from core.text import add_day_usage, est_tokens as _est, _ms, day_key as _day_key
except ImportError:
    try:
        from ..core.text import add_day_usage, est_tokens as _est, _ms, day_key as _day_key
    except ImportError:
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from core.text import add_day_usage, est_tokens as _est, _ms, day_key as _day_key

_CODEX_SYS_TAGS = (
    "environment_context",
    "user_instructions",
    "permissions_instructions",
    "collaboration_mode",
    "skills_instructions",
    "context",
    "file",
    "files",
    "recommended_plugins",
)
_CODEX_TAG_RE = re.compile(
    r"^<\s*(?:" + "|".join(_CODEX_SYS_TAGS) + r")(?:\s|>)", re.I)

CODEX_HOME = os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))


_FAST_TYPE_RX = re.compile(rb'"type"\s*:\s*"([a-zA-Z0-9_-]+)"')
_FAST_ROLE_RX = re.compile(rb'"role"\s*:\s*"([a-zA-Z0-9_-]+)"')
_FAST_NAME_RX = re.compile(rb'"name"\s*:\s*"([^"\\]+)"')
_FAST_CID_RX = re.compile(rb'"call_id"\s*:\s*"([^"\\]+)"')
_RESPONSE_BLOCK_TYPES = frozenset((
    b"message", b"function_call", b"custom_tool_call",
    b"function_call_output", b"custom_tool_call_output",
))
# 保留 compacted 作为时间标记，不加入 ctx，避免原文块号漂移。
_USED_TOP_TYPES = frozenset((
    b"session_meta", b"turn_context", b"token_usage_record",
    b"response_item", b"event_msg", b"compacted",
))
_TURN_TYPES = {"task_started": "start", "turn_started": "start",
               "task_complete": "completed", "turn_complete": "completed",
               "turn_aborted": "aborted", "task_aborted": "aborted"}
_TURN_BYTES = frozenset(t.encode("ascii") for t in _TURN_TYPES)


def _turn_event(pl, timestamp, at):
    """事件定位在两个块之间，不产生新块或把事件正文复制进元数据。"""
    basis = pl["type"]
    kind = _TURN_TYPES[basis]
    tid = pl.get("turn_id")
    event = dict(kind=kind, basis=basis, turn_id=tid if isinstance(tid, str) else "",
                 at=at, ts=_ms(timestamp))
    if kind != "start":
        event["completed_at"] = _ms(pl.get("completed_at"))
    if kind == "completed":
        if pl.get("error") is not None:
            event["kind"] = "failed"
        text = pl.get("last_agent_message")
        if isinstance(text, str) and text.strip():
            # 仅用于匹配同轮公开的助手块。未出现在公开块中的内容不会外发。
            event["reply_digest"] = hashlib.sha256(text.encode("utf8", "replace")).hexdigest()
    return event


def _day(ms):
    if not (0 < ms < 1e14):
        return ""
    return _day_key(ms)


def _raw_lines(path):
    if path.endswith(".zst"):
        for line in _zlines(path):
            # isspace() 在首个非空白字节（如 `{`）立即返回 False，避免 strip() 复制 50 KB 整行
            if line and not line.isspace():
                yield line
        return
    with open(path, "rb") as stream:
        for line in stream:
            if line and not line.isspace():
                yield line


def session_file_sigs(home=None):
    """用 os.scandir 遍历 sessions/YYYY/MM/DD/ 与 archived_sessions/ 下的 rollout-*.jsonl[.zst]。"""
    base = home or CODEX_HOME
    root = os.path.join(base, "sessions")
    out = []
    # Codex 压缩维护会把旧 rollout 挪到扁平的 archived_sessions/，同样含用量记录。
    archived = os.path.join(base, "archived_sessions")
    try:
        with os.scandir(archived) as a_it:
            for fe in a_it:
                name = fe.name
                if not (name.startswith("rollout-")
                        and name.endswith((".jsonl", ".jsonl.zst"))):
                    continue
                try:
                    st = fe.stat()
                except OSError:
                    continue
                out.append((fe.path, (st.st_mtime_ns, st.st_size)))
    except OSError:
        pass
    try:
        y_it = os.scandir(root)
    except OSError:
        return out
    with y_it:
        for ye in y_it:
            try:
                if not ye.is_dir():
                    continue
                m_it = os.scandir(ye.path)
            except OSError:
                continue
            with m_it:
                for me in m_it:
                    try:
                        if not me.is_dir():
                            continue
                        d_it = os.scandir(me.path)
                    except OSError:
                        continue
                    with d_it:
                        for de in d_it:
                            try:
                                if not de.is_dir():
                                    continue
                                f_it = os.scandir(de.path)
                            except OSError:
                                continue
                            with f_it:
                                for fe in f_it:
                                    name = fe.name
                                    if not (name.startswith("rollout-")
                                            and name.endswith((".jsonl", ".jsonl.zst"))):
                                        continue
                                    try:
                                        st = fe.stat()
                                    except OSError:
                                        continue
                                    out.append((fe.path, (st.st_mtime_ns, st.st_size)))
    out.sort(key=lambda x: x[0])
    return out


def session_files(home=None):
    return [p for p, _ in session_file_sigs(home)]


def rows(path):
    if path.endswith(".zst"):
        first = True
        for raw in _zlines(path):
            if first:
                first = False
                if raw.startswith(b"\xef\xbb\xbf"):
                    raw = raw[3:]
            line = raw.decode("utf-8", errors="replace")
            if line.isspace():
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                row = None
            yield row if isinstance(row, dict) else {"_bad": 1}
        return
    with open(path, encoding="utf-8-sig", errors="replace") as stream:
        for line in stream:
            if line.isspace():
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                row = None
            yield row if isinstance(row, dict) else {"_bad": 1}


_BLOCK_KIND = {
    "message": None,                      # 按 role 再判
    "function_call_output": "tool_result",
    "custom_tool_call_output": "tool_result",
    "function_call": "tool_call",
    "custom_tool_call": "tool_call",
}


def _text(pl):
    """message 的 content 可能是 str 或 [{type,text}]。"""
    c = pl.get("content")
    if isinstance(c, str):
        return c
    out = []
    for it in (c or []):
        if isinstance(it, dict):
            out.append(it.get("text") or it.get("input_text") or "")
    return "".join(out)


_JDEC = json.JSONDecoder().decode


def parse(path, keep_ctx=True, tokens=True, lean=False, bloom=None, *, turn_index=False, reply_key=None):
    """解析单个 rollout，返回会话摘要 + ctx + calls，字段与 gen_trace 对齐。

    keep_ctx=False 供 scan() 用：只数块、只留少量 user 文本做标题，不构造
    完整块列表；对 function_call_output / reasoning / 非前 8 条 user 的
    message / 带简单 name 的 function_call 跳过整行 json.loads（实测提速 10x+），
    任何非常规行自动回退到完整 json.loads 保证零漂移。
    """
    # 守候跨分片时只需要事件边界和消息指纹。沿用同一读行器和计块规则，
    # 不把多份重放历史、工具返回和正文放进详情缓存。
    if turn_index:
        keep_ctx = False
    meta, model, matched_reply = {}, "", None
    ctx, calls, head = [], [], []
    nblocks = 0
    has_fresh = [False]   # 已出现逐次 token_usage_record → token_count 累积量会被整体丢弃
    pending = []
    response = []
    markers = []
    want_turns = turn_index or (keep_ctx and not lean)
    events, messages = [], {}
    reset_pending = False
    bad = 0

    def _try_skip_head(hb, has_token_count=None):
        p = hb.find(b'"payload"')
        if p <= 0:
            return False
        tm = _FAST_TYPE_RX.search(hb, 0, p)
        if tm is None or hb.count(b"{", 0, tm.start()) != 1:
            return False
        top_t = tm.group(1)
        if top_t not in _USED_TOP_TYPES:
            # world_state 等 parse() 不消费的顶层类型：直接跳过，
            # 以前整行 json.loads 后丢弃（实测占约 0.7 s 串行时间）。
            return True
        if top_t == b"event_msg":
            if want_turns:
                # 新版 usage 出现后仍需消费终态。载荷可能先出现嵌套字段，不能据此跳过。
                match = _FAST_TYPE_RX.search(hb, p)
                if (not match or hb.count(b"{", p, match.start()) != 1
                        or match.group(1) in _TURN_BYTES):
                    return False
            if has_fresh[0]:
                return True
            pm = _FAST_TYPE_RX.search(hb, p)
            if pm is None:
                return False
            pt = pm.group(1)
            if pt == b"token_count":
                return False
            # 无论 keep_ctx 真假，event_msg 其余类型（exec_command_end /
            # agent_reasoning / agent_message / item_completed 等）都零拷贝跳过。
            # 若 payload.type 不在最前（大括号嵌套 > 1），必须确认整行不含
            # "token_count" 而非只看 512 B 前缀，避免误跳长 payload 的老格式用量。
            if hb.count(b"{", p, pm.start()) == 1:
                return True
            if has_token_count is None:
                return b'"token_count"' not in hb
            return not has_token_count()
        if top_t == b"response_item":
            pm = _FAST_TYPE_RX.search(hb, p)
            if pm is not None and hb.count(b"{", p, pm.start()) == 1:
                pt = pm.group(1)
                if pt not in _RESPONSE_BLOCK_TYPES:
                    return True
                if keep_ctx:
                    return False
                if turn_index and pt == b"message":
                    return False
                if pt in (b"function_call_output", b"custom_tool_call_output"):
                    nonlocal nblocks
                    nblocks += 1
                    return True
                if pt == b"message":
                    if len(head) >= 8:
                        nblocks += 1
                        return True
                    rm = _FAST_ROLE_RX.search(hb, pm.end())
                    if rm and rm.group(1) != b"user":
                        nblocks += 1
                        return True
                elif pt in (b"function_call", b"custom_tool_call"):
                    nm = _FAST_NAME_RX.search(hb, pm.end())
                    if nm:
                        arg_pos = hb.find(b'"arguments"', pm.end())
                        inp_pos = hb.find(b'"input"', pm.end())
                        lim = min(x for x in (arg_pos, inp_pos, len(hb)) if x >= 0)
                        if nm.start() < lim:
                            nblocks += 1
                            pending.append(nm.group(1).decode("utf-8", "replace"))
                            return True
        return False

    def _iter_records():
        jdec = _JDEC
        if not path.endswith(".zst"):
            import mmap as _mmap
            with open(path, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                if not size:
                    return
                try:
                    mm = _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ)
                except (OSError, ValueError):
                    mm = None
                if mm is not None:
                    try:
                        pos = 0
                        while pos < size:
                            nl = mm.find(b"\n", pos)
                            end = nl if nl >= 0 else size
                            if end == pos or (mm[pos] in (13, 32, 9) and not mm[pos:end].strip()):
                                pos = end + 1
                                continue
                            e = end
                            while e > pos and mm[e - 1] in (13, 32, 9):
                                e -= 1
                            if e > pos and mm[e - 1] == 125:
                                is_long = end - pos > 512
                                hb = mm[pos:pos + 512] if is_long else mm[pos:end]
                                if _try_skip_head(
                                        hb,
                                        (lambda: mm.find(b'"token_count"', pos, end) >= 0) if is_long else None):
                                    pos = end + 1
                                    continue
                            raw_b = mm[pos:end]
                            try:
                                row = jdec(raw_b.decode("utf-8"))
                            except UnicodeDecodeError:
                                try:
                                    row = jdec(raw_b.decode("utf-8", "replace"))
                                except (ValueError, RecursionError):
                                    row = None
                            except (ValueError, RecursionError):
                                row = None
                                if raw_b.startswith(b"\xef\xbb\xbf"):
                                    try:
                                        row = jdec(raw_b[3:].decode("utf-8", "replace"))
                                    except (ValueError, RecursionError):
                                        pass
                            yield row if isinstance(row, dict) else {"_bad": 1}
                            pos = end + 1
                    finally:
                        mm.close()
                    return
        for raw in _raw_lines(path):
            if raw.endswith((b"}\n", b"}\r\n", b"}")):
                is_long = len(raw) > 512
                if _try_skip_head(
                        raw[:512] if is_long else raw,
                        (lambda: b'"token_count"' in raw) if is_long else None):
                    continue
            try:
                row = jdec(raw.decode("utf-8"))
            except UnicodeDecodeError:
                try:
                    row = jdec(raw.decode("utf-8", "replace"))
                except (ValueError, RecursionError):
                    row = None
            except (ValueError, RecursionError):
                row = None
                if raw.startswith(b"\xef\xbb\xbf"):
                    try:
                        row = jdec(raw[3:].decode("utf-8", "replace"))
                    except (ValueError, RecursionError):
                        pass
            yield row if isinstance(row, dict) else {"_bad": 1}

    for d in _iter_records():
        if d.get("_bad"):
            bad += 1
            continue
        t = d.get("type")
        pl = d.get("payload") or {}
        pt = pl.get("type") if isinstance(pl, dict) else None

        if want_turns and t == "event_msg" and isinstance(pt, str) and pt in _TURN_TYPES:
            events.append(_turn_event(pl, d.get("timestamp"), nblocks))
            continue

        if t == "session_meta":
            source = pl.get("source")
            sub = source.get("subagent") if isinstance(source, dict) else None
            spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
            parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
            meta = {"sid": pl.get("session_id") or pl.get("id") or "", "cwd": pl.get("cwd") or "",
                    "parent": parent if isinstance(parent, str) else "",
                    "cli": pl.get("cli_version") or "",
                    "provider": pl.get("model_provider") or "",
                    "ts": _ms(d.get("timestamp"))}
            # SessionMeta.session_id 是根线程，id 才是当前线程。仅有一个字段的
            # 旧记录仍用原有 SID。守候根线程时不要扫描或缓存其他线程的正文。
            if want_turns and pl.get("id") and pl["id"] != meta["sid"]:
                meta["_turn_other_thread"] = True
                if turn_index:
                    break
            continue
        if t == "compacted":
            markers.append({"at": nblocks, "ts": _ms(d.get("timestamp")),
                            "kind": "compacted", "marker_only": True})
            pending.clear()
            response.clear()
            reset_pending = True
            continue
        if t == "turn_context":
            model = pl.get("model") or model
            continue

        if turn_index and t != "response_item":
            continue

        if t == "token_usage_record":
            # Codex 的行序是「assistant message → function_call → usage 记录」，
            # 也就是 usage 前紧邻的那批 function_call 属于**本次**调用，不是上一次。
            has_fresh[0] = True
            u = pl.get("usage") or {}
            calls.append({"pin": u.get("input_tokens") or 0,
                          "hit": u.get("cached_input_tokens") or 0,
                          "pout": u.get("output_tokens") or 0,
                          "ts": _ms(d.get("timestamp")), "model": model, "ctxN": nblocks,
                          "turn": pl.get("turn_id") or pl.get("root_turn_id") or "",
                          "tool": _tool_label(pending)})
            if response:
                calls[-1]["ctxN"] = response[0]
                calls[-1]["_response"] = response
                response = []
            if reset_pending and calls[-1]["pin"]:
                calls[-1]["reset_before"] = True
                reset_pending = False
            pending = []
            continue

        if t == "response_item":
            k = _BLOCK_KIND.get(pt)
            if pt == "message":
                role = pl.get("role") or "assistant"
                k = {"user": "user", "assistant": "assistant"}.get(role, "injected")
                # Codex 把 environment_context / recommended_plugins 也塞成
                # role=user 的 message，块分类和标题都必须把它们排除掉
            if k:
                nblocks += 1
            if turn_index:
                if pt == "message" and pl.get("role") in ("user", "assistant"):
                    txt = _text(pl)
                    if not txt.strip():
                        continue
                    item = dict(kind=k, at=nblocks-1, ts=_ms(d.get("timestamp")))
                    if k == "user":
                        if _CODEX_TAG_RE.match(txt.lstrip()) or txt.lstrip().startswith(("<", "# AGENTS.md instructions")):
                            continue
                        item["digest"] = hashlib.sha256(txt.encode("utf8", "replace")).hexdigest()
                    else:
                        if pl.get("phase") not in (None, "final_answer"):
                            continue
                        tid = pl.get("turn_id")
                        item.update(final=pl.get("phase") == "final_answer",
                                    turn_id=tid if isinstance(tid, str) else "",
                                    digest=hashlib.sha256(txt.encode("utf8", "replace")).hexdigest())
                        if reply_key == (item["at"], item["digest"]):
                            matched_reply = txt
                    events.append(item)
                continue
            if pt in ("function_call", "custom_tool_call"):
                pending.append(pl.get("name") or "?")
            if not keep_ctx:
                if k == "user" and len(head) < 8:
                    txt = _text(pl)
                    if not _CODEX_TAG_RE.match(txt.lstrip()):
                        head.append({"k": "user", "t": txt})
                continue
            if k:
                txt = _text(pl) if pt == "message" else (
                    pl.get("arguments") or pl.get("input") or "")
                if pt in ("function_call_output", "custom_tool_call_output"):
                    txt = pl.get("output") or ""
                if not isinstance(txt, str):
                    txt = json.dumps(txt, ensure_ascii=False)
                if k == "user" and _CODEX_TAG_RE.match(txt.lstrip()):
                    k = "injected"
                if want_turns and k == "assistant" and pl.get("role") == "assistant":
                    phase = pl.get("phase")
                    tid = pl.get("turn_id")
                    messages[len(ctx)] = (
                        phase if phase in ("final_answer", "commentary", None) else "other",
                        tid if isinstance(tid, str) else "")
                if k in ("assistant", "tool_call"):
                    response.append(len(ctx))
                elif k == "user":
                    response.clear()
                    pending.clear()
                kind_label = {"user": ("用户输入", "user"),
                              "assistant": ("助手回复", "assistant"),
                              "tool_call": ("工具参数 · %s" % (pl.get("name") or ""), ""),
                              "tool_result": ("工具返回 · %s" % (pl.get("name") or ""), ""),
                              "injected": ("系统提示", "")}[k]
                if k == "user" and len(head) < 8 and not _CODEX_TAG_RE.match(txt.lstrip()):
                    head.append({"k": "user", "t": txt})
                if bloom is not None:
                    bloom.add(txt)
                ctx.append({"k": k, "l": kind_label[0], "n": len(txt), "t": "" if lean else txt,
                            "c": "", "ts": _ms(d.get("timestamp")),
                            "e": _est(txt) if tokens else 0, "src": "codex"})
                if k in ("tool_call", "tool_result"):
                    from core.events import is_shell, command, exit_code
                    tool = pl.get("name") or ""
                    ctx[-1].update(tool=tool, cid=pl.get("call_id"), exit_code=exit_code(pl))
                    if k == "tool_call" and is_shell(tool):
                        ctx[-1]["c"] = command(txt)
            continue

        if t == "event_msg" and pt == "token_count":
            info = pl.get("info") or {}
            tot = info.get("total_token_usage") or {}
            last = info.get("last_token_usage") or {}
            if tot or last:      # 实测存在 info:null 的空事件
                calls.append({"_legacy": (tot, last), "ts": _ms(d.get("timestamp")), "model": model,
                              "ctxN": nblocks, "turn": "", "tool": ""})
            continue

    # 末尾残留的 pending 属于「还没落 usage 记录的调用」（如 turn_aborted），
    # 不能回填给上一条，否则工具名会错位一次。

    calls = _normalize_calls(calls)
    if markers:
        meta["_compactions"] = markers
    if events:
        meta["_turn_events"] = events
    if messages:
        meta["_turn_messages"] = messages
    for c in calls:
        for idx in c.pop("_response", ()):
            b = ctx[idx]
            b["seq"] = c["seq"]
            if b["k"] == "assistant" and not lean:
                c.setdefault("out", []).append({"kind": "assistant", "label": "助手回复",
                                                "text": b["t"], "idx": idx})

    sid = meta.get("sid") or os.path.basename(path).replace("rollout-", "").split(".")[0]
    cwd = meta.get("cwd") or ""
    title = _title(head if (not keep_ctx or lean) else ctx, cwd)
    result = {"meta": meta, "model": model, "ctx": ctx, "calls": calls,
              "sid": sid, "cwd": cwd, "title": title, "bad": bad}
    if turn_index and reply_key is not None:
        result["reply"] = matched_reply
    return result


def _tool_label(names):
    names = [n for n in names if n]
    if not names:
        return ""
    return names[0] if len(names) == 1 else "%s×%d" % (names[0], len(names))


def _normalize_calls(raw):
    """老格式（只有累计量）在这里做差分；新格式原样通过。
    差分只在「整个会话没有任何逐次记录」时启用，绝不与逐次记录混用。"""
    fresh = [c for c in raw if "_legacy" not in c]
    if fresh:
        for i, c in enumerate(fresh):
            c["seq"] = i + 1
        return fresh
    out, prev = [], {}
    for c in raw:
        tot, last = c["_legacy"]
        src = tot or last
        delta = {}
        for k, f in (("input_tokens", "pin"), ("cached_input_tokens", "hit"),
                     ("output_tokens", "pout")):
            cur = src.get(k) or 0
            delta[f] = max(0, cur - prev.get(k, 0)) if tot else cur
            prev[k] = cur
        if not any(delta.values()):
            continue
        delta.update(seq=len(out) + 1, ts=c["ts"], model=c["model"],
                     ctxN=c["ctxN"], turn=c["turn"], tool=c["tool"])
        out.append(delta)
    return out


_INJ_HEAD = ("# Files mentioned", "# AGENTS.md", "# Tools", "# Environment")


def _title(ctx, cwd):
    for b in ctx:
        txt = b["t"].strip()
        if b["k"] != "user" or not txt:
            continue
        # 注入的环境/插件/文件清单也走 role=user 的 message，标题要跳过它们
        if _CODEX_TAG_RE.match(txt):
            continue
        if txt.startswith(_INJ_HEAD):
            continue
        first = " ".join(txt.split())
        return first[:40] + ("…" if len(first) > 40 else "")
    return os.path.basename((cwd or "").rstrip("/\\")) or "(无标题)"


def _merge_calls(parts):
    """同一 session_id 的多个 rollout 是 resume 出的时间分片，按时间合并。

    resume 会重放历史，重叠的调用按 (ts, pin, pout, model) 去重——同一次
    请求在重放里会得到完全相同的四元组，而两次真实请求撞在同一毫秒且
    token 数完全相同的概率可以忽略。
    """
    out, seen = [], set()
    for cs in parts:
        for c in cs:
            k = (c["ts"], c["pin"], c["pout"], c["model"])
            if k in seen:
                continue
            seen.add(k)
            out.append(c)
    out.sort(key=lambda c: c["ts"] or 0)
    for i, c in enumerate(out):
        c["seq"] = i + 1
    return out


# 文件级解析缓存：path → ((mtime_ns, size), 轻量解析结果)。
# 日常只有正在写入的那一两个 rollout 会变，其余直接命中，全库扫描不会
# 每次都把 100+ MB 历史重新解压一遍。
_PARSED = {}
_PARSED_PRUNE_AT = 4096


def _parse_cached(p):
    global _PARSED_PRUNE_AT
    try:
        st = os.stat(p)
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    hit = _PARSED.get(p)
    if hit and hit[0] == key:
        return hit[1]
    r = parse(p, keep_ctx=False)     # 只要摘要，不构造块列表
    _PARSED[p] = (key, r)
    # 超过阈值时按当前存活文件数动态抬高下次清理水位，避免真实 rollout > 4096 时
    # 每次未命中都重走全盘 session_files() 退化成 O(N^2)。
    if len(_PARSED) > _PARSED_PRUNE_AT:
        live = set(session_files())
        for k in [k for k in _PARSED if k not in live]:
            _PARSED.pop(k, None)
        _PARSED_PRUNE_AT = max(4096, len(_PARSED) + max(1024, len(_PARSED) // 2))
    return r


def scan(home=None):
    """与 gen_trace.scan_file() 同构的会话摘要列表。

    同一 sid 可能对应多个 rollout（codex 每次 resume 新开一个文件并重放
    历史），逐个出摘要会让同一次调用被重复计入、会话列表里也出现重复项，
    所以先按 sid 分组，合并成一条会话再汇总。

    串行版：索引扫描池会改用 `parse_one` 逐文件并行 + `merge_parsed`，
    本机 73 个 rollout 实测 4.25 s → 2.23 s（最大的 rollout 自己就要 2 s，
    并行后受它封顶）。
    """
    items = []
    for p in session_files(home):
        try:
            r = _parse_cached(p)
        except Exception as e:
            print("token-trace: 跳过 %s（%s: %s）" % (p, type(e).__name__, e))
            continue
        if r is not None:
            items.append((p, r))
    return merge_parsed(items)


def parse_one(path):
    """子进程任务：解析一个 rollout，只出摘要（不建块列表）。

    返回值必须可 pickle，且不带 _PARSED 缓存（子进程生命周期短）。
    """
    return path, parse(path, keep_ctx=False)


def merge_parsed(items, mtime_map=None):
    """把 [(path, parse 结果)] 按 sid 汇总成会话摘要（scan 的纯后半段）。"""
    groups = collections.OrderedDict()
    for p, r in items:
        if mtime_map is not None and p in mtime_map:
            mt = mtime_map[p]
        else:
            try:
                mt = os.path.getmtime(p)
            except OSError:
                mt = 0
        g = groups.get(r["sid"])
        if g is None:
            groups[r["sid"]] = {"r": r, "parts": [r["calls"]],
                                "file": p, "mtime": mt, "selected_mtime": mt, "files": 1}
        else:
            g["parts"].append(r["calls"])
            g["files"] += 1
            g["mtime"] = max(g["mtime"], mt)
            if (len(r["calls"]), mt) > (len(g["r"]["calls"]), g["selected_mtime"]):
                g["selected_mtime"] = mt
                g["r"] = r          # 块级上下文取最完整的那份
                g["file"] = p

    out = []
    for sid, g in groups.items():
        r = g["r"]
        cs = _merge_calls(g["parts"])
        billed = [c for c in cs if c["pin"]]
        pin = sum(c["pin"] for c in billed)
        hit = sum(c["hit"] for c in billed)
        pout = sum(c["pout"] for c in billed)
        models, days, day_models, daily = {}, {}, {}, {}
        turns = set()
        for c in billed:      # days 与 calls/pin 同口径
            m = c["model"]
            if m and c["pin"]:
                models[m] = models.get(m, 0) + c["pin"]
            add_day_usage(days, day_models, daily, _day(c["ts"]), m, c["pin"], c["hit"], c["pout"])
            if c["turn"]:
                turns.add(c["turn"])
        out.append({
            "path": "codex://" + sid, "id": "codex-" + sid,
            "ai": r["title"], "turns": len(turns), "calls": len(billed),
            "credit": 0, "pin": pin, "pout": pout, "hit": hit,
            "miss": pin - hit, "rate": (hit / pin) if pin else 0,
            "models": models, "votes": {k: {k: v} for k, v in models.items()},
            "days": days, "day_models": day_models, "_day_usage": daily, "agent": "codex",
            "is_sub": int(bool(r["meta"].get("parent"))), "root": r["meta"].get("parent") or "",
            "first_ts": cs[0]["ts"] if cs else 0,
            "agent_calls": [], "agent_reqs": [sid], "skipped": r["bad"], "meta_ok": True,
            "ws": r["cwd"] or "(未知工作区)", "src": "codex",
            "raw_calls": len(cs), "file": g["file"],
            "mtime": g["mtime"], "parts": g["files"],
        })
    return out


def build(path, file_hint=None, tokens=True, lean=False, bloom=None):
    """伪路径 codex://<sid> → (ctx, calls, meta, turns)。

    同一 sid 的多个分片里取 calls 最多的那份：块级详情必须与 calls 同源，
    把不同分片的块拼在一起会让 ctxN 错位。会话级统计走 scan() 的合并口径。
    """
    sid = path.split("://", 1)[1]
    best = None
    seen = set()
    # 调用方已知最完整分片路径时直接解析，避免枚举全部 rollout 并避免文件名 uuid
    # 不匹配时退回全库扫描。
    if file_hint and os.path.isfile(file_hint):
        seen.add(file_hint)
        try:
            r = parse(file_hint, tokens=tokens, lean=lean, bloom=bloom)
            if r["sid"] == sid:
                best = r
        except Exception:
            pass
    if best is None:
        files = session_files()
        # 文件名里带 sid 的前 8 位（uuid 足够唯一），先缩小到 1–3 个文件再解析，
        # 否则每次打开会话都要把上百个 rollout 全解一遍。
        cand = [p for p in files if p not in seen and sid[:8] in os.path.basename(p)]
        # 先在候选里直接完整解析：命中就只解一遍。旧写法是「_parse_cached 定位 →
        # parse 完整解析」，同一个文件被读两遍（冷进程里 _PARSED 空，代价翻倍，
        # 实测外部源摘要预热 6.6 s 里一半是这重复）。候选通常 1–3 个文件，直接
        # 完整解析反而更快。
        # 多候选文件时（resume 多分片或 8 位前缀碰撞）：先用轻量 _parse_cached 挑出
        # 唯一胜出分片，再对它执行一次目标解析，避免 lean=True 被迫退回 False 并
        # 给所有无关/次要分片构造完整 ctx 正文。
        if len(cand) > 1 and (lean or bloom is not None):
            ranked = []
            for p in cand:
                seen.add(p)
                try:
                    r = _parse_cached(p)
                except Exception:
                    continue
                if r is not None and r["sid"] == sid:
                    ranked.append((len(r["calls"]), p))
            ranked.sort(key=lambda x: -x[0])
            for _, best_p in ranked:
                try:
                    r = parse(best_p, tokens=tokens, lean=lean, bloom=bloom)
                    if r["sid"] == sid:
                        best = r
                        break
                except Exception:
                    continue
        else:
            for p in cand:
                seen.add(p)
                try:
                    r = parse(p, tokens=tokens, lean=lean, bloom=bloom)
                except Exception:
                    continue
                if r["sid"] == sid and (best is None or len(r["calls"]) > len(best["calls"])):
                    best = r
    if best is None:
        # 前缀只是加速：Codex resume 时新 rollout 的文件名 uuid 与内部 session_id
        # 可能不同，只看前缀会漏（实测 01a2334a 命中 3 个无关文件，真正的 sid 在
        # 01a2334b 文件里）。回退全量时用 _parse_cached 的轻量结果定位（scan 首页
        # 已经解析过，走缓存），只对真正命中的分片做完整解析。否则一次回退要把
        # 1300 个 rollout、几百 MB 全部重解一遍，实测 49 秒。
        ranked = []
        for p in files:
            if p in seen:
                continue
            seen.add(p)
            try:
                r = _parse_cached(p)
            except Exception:
                continue
            if r is not None and r["sid"] == sid:
                ranked.append((len(r["calls"]), p))
        ranked.sort(key=lambda x: -x[0])
        for _, best_p in ranked:
            try:
                r = parse(best_p, tokens=tokens, lean=lean, bloom=bloom)
                if r["sid"] == sid:
                    best = r
                    break
            except Exception:
                continue
    if best is not None:
        r = best
        cs = r["calls"]
        for i, c in enumerate(cs):
            c.setdefault("seq", i + 1)
            c.setdefault("out", [])
            c.setdefault("vf", 0)
            c.setdefault("credit", 0)
            c.setdefault("src", "codex")
        turns = sorted({c["turn"] for c in cs if c["turn"]})
        meta = {"aiTitle": r["title"], "_compactions": r["meta"].get("_compactions", []), "_skipped_lines": r["bad"]}
        for key in ("_turn_events", "_turn_messages", "_turn_other_thread"):
            if key in r["meta"]:
                meta[key] = r["meta"][key]
        return r["ctx"], cs, meta, turns
    raise KeyError("codex session not found: " + sid)


def _iter_block_lines(file_path):
    """按文件类型生成 (raw_b, is_first) 行流：.jsonl 走 mmap 零拷贝，.zst 走流式解压。"""
    if file_path.endswith((".zst", ".zstd")):
        first = True
        for raw_b in _zlines(file_path):
            if raw_b and not raw_b.isspace():
                yield raw_b, first
                first = False
        return
    import mmap as _mmap
    with open(file_path, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        if not size:
            return
        mm = _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ)
        try:
            pos = 0
            while pos < size:
                nl = mm.find(b"\n", pos)
                end = nl if nl >= 0 else size
                if end == pos or (mm[pos] in (13, 32, 9) and not mm[pos:end].strip()):
                    pos = end + 1
                    continue
                yield mm[pos:end], pos == 0
                pos = end + 1
        finally:
            mm.close()


def search_blocks_early(file_path, term, needles, fold, max_rows, hit_fn):
    """Codex JSONL / .jsonl.zst 的单趟早停块检索。

    未命中行只用头 512 字节计数块号（跳过 json.loads）；命中行精确解码并校验，
    回复与工具消息按同一块号检索，收满 max_rows 即刻返回（.zst 随即停止解压）。
    """
    if (not file_path or not needles or not term or not os.path.isfile(file_path)):
        return "fallback", None
    try:
        if os.path.getsize(file_path) == 0:
            return "empty", []
        rows = []
        any_byte_hit = False
        may_have_turn = False
        blk_idx = 0
        call_names = {}
        for raw_b, is_first in _iter_block_lines(file_path):
            hb = raw_b[:512] if len(raw_b) > 512 else raw_b
            p_off = hb.find(b'"payload"')
            fast_cnt = None
            pt_fast = None
            if p_off > 0:
                tm = _FAST_TYPE_RX.search(hb, 0, p_off)
                if tm is not None and hb.count(b"{", 0, tm.start()) == 1:
                    top_t = tm.group(1)
                    if top_t != b"response_item":
                        fast_cnt = 0
                    else:
                        pm = _FAST_TYPE_RX.search(hb, p_off)
                        if pm is not None and hb.count(b"{", p_off, pm.start()) == 1:
                            pt_fast = pm.group(1)
                            fast_cnt = 1 if pt_fast in _RESPONSE_BLOCK_TYPES else 0
            if fast_cnt == 0:
                continue
            if is_first and raw_b.startswith(b"\xef\xbb\xbf"):
                raw_b = raw_b[3:]
            hay = raw_b.lower() if fold else raw_b
            line_hit = any(n in hay for n in needles)
            if not line_hit:
                if fast_cnt == 1 and raw_b.rstrip(b" \t\r\n").endswith(b"}"):
                    if pt_fast in (b"function_call", b"custom_tool_call"):
                        cm = _FAST_CID_RX.search(hb, p_off)
                        nm = _FAST_NAME_RX.search(hb, p_off)
                        if (cm is None or nm is None) and len(raw_b) > 512:
                            tail = raw_b[-512:]
                            if cm is None:
                                cm = _FAST_CID_RX.search(tail)
                            if nm is None:
                                nm = _FAST_NAME_RX.search(tail)
                        if cm and nm:
                            call_names[cm.group(1).decode("utf-8", "replace")] = nm.group(1).decode("utf-8", "replace")
                            blk_idx += 1
                            continue
                    else:
                        blk_idx += 1
                        continue
            else:
                any_byte_hit = True
            try:
                d = json.loads(raw_b)
            except UnicodeDecodeError:
                try:
                    d = json.loads(raw_b.decode("utf-8", "replace"))
                except (ValueError, RecursionError):
                    continue
            except (ValueError, RecursionError):
                continue
            if not isinstance(d, dict) or d.get("type") != "response_item":
                continue
            pl = d.get("payload") or {}
            pt = pl.get("type") if isinstance(pl, dict) else None
            k = _BLOCK_KIND.get(pt)
            if pt == "message":
                role = pl.get("role") or "assistant"
                k = {"user": "user", "assistant": "assistant"}.get(role, "injected")
            if not k:
                continue
            cur_idx = blk_idx
            blk_idx += 1
            if pt in ("function_call", "custom_tool_call"):
                cid = pl.get("call_id")
                tname = pl.get("name") or ""
                if cid and tname:
                    call_names[cid] = tname
            if not line_hit:
                continue
            txt = _text(pl) if pt == "message" else (
                pl.get("arguments") or pl.get("input") or "")
            if pt in ("function_call_output", "custom_tool_call_output"):
                txt = pl.get("output") or ""
            if not isinstance(txt, str):
                txt = json.dumps(txt, ensure_ascii=False)
            if k == "user" and _CODEX_TAG_RE.match(txt.lstrip()):
                k = "injected"
            mpos, _ = hit_fn(txt, term, 1)
            if k == "user" and not may_have_turn and (mpos or " " in term):
                # turn["q"] 来自 bridge._turn_objects 的前 120 字符（空白折叠）：
                # 仅当前 120 字真正命中时才可能命中 turns，避免每条 user 都迫使 scope=all 回退重解。
                if hit_fn(" ".join(txt.split())[:120], term, 1)[0]:
                    may_have_turn = True
            if mpos:
                tname = pl.get("name") or ""
                if k == "tool_result" and not tname and pl.get("call_id"):
                    tname = call_names.get(pl.get("call_id")) or ""
                label = {"user": "用户输入", "assistant": "助手回复",
                         "tool_call": "工具参数 · %s" % tname,
                         "tool_result": "工具返回 · %s" % tname,
                         "injected": "系统提示"}[k]
                rows.append((cur_idx, k, label, len(txt), txt, mpos[0]))
                if max_rows and len(rows) >= max_rows:
                    return "full", rows
        if not any_byte_hit:
            return "empty", []
        if not may_have_turn:
            return "complete", rows
        return "done", rows
    except (OSError, ValueError, RuntimeError):
        return "fallback", None


def find_blocks_fast(file_path, term, needles, fold, max_hits, max_parts,
                     part_chars, qenc, sid, ws, hit_fn):
    """Codex JSONL / .jsonl.zst 的单趟行级 /find：未命中行跳过 json.loads，结果与全解逐字段一致。"""
    if (not file_path or not needles or not term or not os.path.isfile(file_path)):
        return None
    try:
        if os.path.getsize(file_path) == 0:
            return []
        rows = []
        blk_idx = 0
        call_names = {}
        for raw_b, is_first in _iter_block_lines(file_path):
            hb = raw_b[:512] if len(raw_b) > 512 else raw_b
            p_off = hb.find(b'"payload"')
            fast_cnt = None
            pt_fast = None
            if p_off > 0:
                tm = _FAST_TYPE_RX.search(hb, 0, p_off)
                if tm is not None and hb.count(b"{", 0, tm.start()) == 1:
                    top_t = tm.group(1)
                    if top_t != b"response_item":
                        fast_cnt = 0
                    else:
                        pm = _FAST_TYPE_RX.search(hb, p_off)
                        if pm is not None and hb.count(b"{", p_off, pm.start()) == 1:
                            pt_fast = pm.group(1)
                            fast_cnt = 1 if pt_fast in _RESPONSE_BLOCK_TYPES else 0
            if fast_cnt == 0:
                continue
            if is_first and raw_b.startswith(b"\xef\xbb\xbf"):
                raw_b = raw_b[3:]
            hay = raw_b.lower() if fold else raw_b
            line_hit = any(n in hay for n in needles)
            if not line_hit:
                if fast_cnt == 1 and raw_b.rstrip(b" \t\r\n").endswith(b"}"):
                    if pt_fast in (b"function_call", b"custom_tool_call"):
                        cm = _FAST_CID_RX.search(hb, p_off)
                        nm = _FAST_NAME_RX.search(hb, p_off)
                        if (cm is None or nm is None) and len(raw_b) > 512:
                            tail = raw_b[-512:]
                            if cm is None:
                                cm = _FAST_CID_RX.search(tail)
                            if nm is None:
                                nm = _FAST_NAME_RX.search(tail)
                        if cm and nm:
                            call_names[cm.group(1).decode("utf-8", "replace")] = nm.group(1).decode("utf-8", "replace")
                            blk_idx += 1
                            continue
                    else:
                        blk_idx += 1
                        continue
            try:
                d = json.loads(raw_b)
            except UnicodeDecodeError:
                try:
                    d = json.loads(raw_b.decode("utf-8", "replace"))
                except (ValueError, RecursionError):
                    continue
            except (ValueError, RecursionError):
                continue
            if not isinstance(d, dict) or d.get("type") != "response_item":
                continue
            pl = d.get("payload") or {}
            pt = pl.get("type") if isinstance(pl, dict) else None
            k = _BLOCK_KIND.get(pt)
            if pt == "message":
                role = pl.get("role") or "assistant"
                k = {"user": "user", "assistant": "assistant"}.get(role, "injected")
            if not k:
                continue
            cur_idx = blk_idx
            blk_idx += 1
            if pt in ("function_call", "custom_tool_call"):
                cid = pl.get("call_id")
                tname = pl.get("name") or ""
                if cid and tname:
                    call_names[cid] = tname
            if not line_hit:
                continue
            txt = _text(pl) if pt == "message" else (
                pl.get("arguments") or pl.get("input") or "")
            if pt in ("function_call_output", "custom_tool_call_output"):
                txt = pl.get("output") or ""
            if not isinstance(txt, str):
                txt = json.dumps(txt, ensure_ascii=False)
            if k == "user" and _CODEX_TAG_RE.match(txt.lstrip()):
                k = "injected"
            mpos, capped = hit_fn(txt, term, max_hits)
            if not mpos:
                continue
            parts = sorted(set(mp // part_chars for mp in mpos))
            lo = max(0, mpos[0] - 60)
            hi = min(len(txt), mpos[0] + len(term) + 90)
            tname = pl.get("name") or ""
            if k == "tool_result" and not tname and pl.get("call_id"):
                tname = call_names.get(pl.get("call_id")) or ""
            label = {"user": "用户输入", "assistant": "助手回复",
                     "tool_call": "工具参数 · %s" % tname,
                     "tool_result": "工具返回 · %s" % tname,
                     "injected": "系统提示"}[k]
            rows.append({
                "kind": "block", "sid": sid, "ws": ws, "idx": cur_idx,
                "label": label, "btype": k, "chars": len(txt),
                "count": len(mpos), "capped": capped,
                "positions": mpos[:5], "parts": parts[:max_parts],
                "parts_total": len(parts), "pos": mpos[0],
                "snippet": txt[lo:hi],
                "href": "/s/%s/b/%d?part=%d&%s" % (sid, cur_idx, parts[0], qenc),
            })
        return rows
    except (OSError, ValueError, RuntimeError):
        return None


if __name__ == "__main__":
    ss = scan()
    print("会话 %d  调用 %d  pin %s  hit %s  pout %s"
          % (len(ss), sum(s["calls"] for s in ss), format(sum(s["pin"] for s in ss), ","),
             format(sum(s["hit"] for s in ss), ","), format(sum(s["pout"] for s in ss), ",")))
    for s in ss:
        r = parse(s["file"])
        kinds = collections.Counter(b["k"] for b in r["ctx"])
        tools = collections.Counter(b["c"] for b in r["ctx"] if b["k"] == "tool_call")
        print("  %-38s calls=%3d pin=%9s blocks=%3d %s"
              % (s["id"][:38], s["calls"], format(s["pin"], ","), len(r["ctx"]), s["ai"][:24]))
        print("     块 %s  工具 %s" % (dict(kinds), tools.most_common(4)))
