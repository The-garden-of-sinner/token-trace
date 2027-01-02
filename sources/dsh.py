#!/usr/bin/env python3
"""DeepSeek Harness（DSH）数据源，只读。

会话文件：`$DSH_HOME/sessions/<workspace>/session-<uuid>/session.v4.jsonl.zstd`
  - 追加式事件流，每行一个事件；文件是**多帧 zstd**（每次 flush 一帧），
    必须逐帧解码，只解第一帧会静默丢掉后续内容；
  - 事件：`session` / `session/title` / `turn/start` / `user/message` /
    `assistant/message` / `tool/call` / `tool/result` / `turn/end` …；
  - 用量在 `assistant/message.data.usage`：
        inputTokens       未命中缓存的输入
        cacheReadTokens   命中缓存
        cacheWriteTokens  写入缓存
        outputTokens      输出
    `pin = input + cacheRead + cacheWrite`，`hit = cacheRead`，`pout = output`；
  - 模型在 `assistant/message.data.message.source.model`；
  - `session.delegationDepth > 0` 表示子代理会话。

口径边界：这里做的是**会话 / 调用 / 消息块**粒度。DSH 的 surface 级分类
（system / tools / message 的 token 归属）在它自己的 projection 里，事件流
只有原始消息，因此本模块不宣称逐 token 的 system/tools 拆分。
"""
import collections
import glob
import json
import os
import re

try:                                  # 作为包导入（gen_trace / trace_server）
    from ._zstd import decompress as _zdec, iter_lines_raw as _zlines
except ImportError:                   # 直接运行本文件自测
    from _zstd import decompress as _zdec, iter_lines_raw as _zlines

try:
    from core.text import add_day_usage, _ms, day_key, est_tokens as _est
except ImportError:
    try:
        from ..core.text import add_day_usage, _ms, day_key, est_tokens as _est
    except ImportError:
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from core.text import add_day_usage, _ms, day_key, est_tokens as _est

DSH_HOME = os.environ.get("DSH_HOME", os.path.expanduser("~/.dsh"))
SESSION_FILE = "session.v4.jsonl.zstd"

# 需要的事件类型（高频事件放最前减少子串扫描次数）。
# keep_ctx=False 时连 tool/result 与多余 user/message 也在字节层直接计块跳过，零 json.loads。
_WANT = ('"tool/result"', '"assistant/message"', '"tool/call"', '"turn/start"',
         '"user/message"', '"session"', '"session/title"')
_WANT_B = tuple(k.encode("ascii") for k in _WANT)
_DSH_USED_TYPES = frozenset((
    b"session", b"assistant/message", b"user/message", b"turn/start",
    b"session/title", b"tool/call", b"tool/result",
))
# 详情路径额外需要的事件：job/settled（shell 退出码与信号）与 system/message（系统提示）。
# 索引/扫描路径（keep_ctx=False）不需要它们，保持原预筛集合以免扫描变慢。
_DSH_CTX_WANT = _WANT + ('"job/settled"', '"system/message"')
_DSH_CTX_WANT_B = tuple(k.encode("ascii") for k in _DSH_CTX_WANT)
_DSH_CTX_USED_TYPES = frozenset(set(_DSH_USED_TYPES) | {b"job/settled", b"system/message"})
_DSH_TYPE_RX = re.compile(rb'"type"\s*:\s*"([^"]+)"')
_DSH_NAME_RX = re.compile(rb'"(?:name|tool)"\s*:\s*"([^"\\]+)"')
_JDEC = json.JSONDecoder().decode

# DSH shell 结果尾部标记（见 dsh-shell/src/render.ts parseExitStatus 与
# dsh-tool-bash/src/render.ts renderResult）：非零退出码或信号才追加标记，
# 两者都没有即表示干净退出 0；后台提升与输出转存提示另行区分。
_SHELL_EXIT_LINE = re.compile(r"^\[exit code: (-?\d+)\]$")
_SHELL_SIGNAL_LINE = re.compile(r"^\[killed by signal: ([^\]\n]+)\]$")
_SHELL_STILL_RUNNING = re.compile(
    r"\[still running after \d+ms; moved to background job [^\]]+\]\s*$")
_SHELL_SPILL_NOTE = re.compile(
    r"\n\n\(Omitted \d+ bytes\. Full formatted result stored at: [^\n]*\)\s*$")


def _marker_status(text):
    """从 shell 工具返回文本恢复 (exit_code, signal, running)。

    只有末尾（可带一条转存提示）的独立标记行才作数；正文里像标记的字符串
    不算。返回 exit_code=None 表示文本本身没有结论。"""
    t = _SHELL_SPILL_NOTE.sub("", text.rstrip())
    if _SHELL_STILL_RUNNING.search(t):
        return None, None, True
    last = t.rsplit("\n", 1)[-1]
    m = _SHELL_SIGNAL_LINE.match(last)
    if m:
        return None, m.group(1), False
    m = _SHELL_EXIT_LINE.match(last)
    if m:
        return int(m.group(1)), None, False
    return 0, None, False


def _settled_info(data):
    """job/settled.data → 终态信息；detail 见 processOutcome（可带 sandbox 附注）。"""
    status = str(data.get("status") or "")
    detail = data.get("detail")
    code = data.get("exitCode")
    if type(code) is not int:
        code = None
    signal = None
    if isinstance(detail, str):
        d = detail.strip()
        m = re.match(r"exit code:\s*(-?\d+)", d)
        if m:
            code = int(m.group(1))
        else:
            m = re.match(r"signal:\s*([^;]+)", d)
            if m:
                signal = m.group(1).strip()
            elif d == "killed before exit":
                signal = "killed"
    if status == "killed" and not signal and code is None:
        signal = "killed"
    return {"status": status, "code": code, "signal": signal}


def _apply_settled(rblk, info):
    """把 job/settled 的终态写到对应 shell 工具结果块。"""
    code = info.get("code")
    if code is not None:
        if rblk.get("tool_status") == "error" and code == 0:
            rblk.pop("running_result", None)
            return
        rblk["exit_code"] = code
        rblk.pop("running_result", None)
        return
    if info.get("signal") or info.get("status") == "killed":
        rblk.pop("running_result", None)
        rblk.pop("exit_code", None)
        if info.get("signal"):
            rblk["exit_signal"] = info["signal"]
        if rblk.get("tool_status") != "error":
            rblk["tool_status"] = "canceled"
    elif info.get("status") == "failed":
        rblk.pop("exit_code", None)
        rblk["tool_status"] = "error"

# path → ((mtime_ns, size), 轻量结果)，只在文件变动时重新解压
_PARSED = {}
_PARSED_PRUNE_AT = 4096


def session_file_sigs(home=None):
    """用 os.scandir 遍历 sessions/<ws>/session-*/session.v4.jsonl.zstd 并复用 stat。"""
    root = os.path.join(home or DSH_HOME, "sessions")
    out = []
    try:
        ws_it = os.scandir(root)
    except OSError:
        return out
    with ws_it:
        for we in ws_it:
            try:
                if not we.is_dir():
                    continue
                s_it = os.scandir(we.path)
            except OSError:
                continue
            with s_it:
                for se in s_it:
                    if not se.name.startswith("session-"):
                        continue
                    try:
                        if not se.is_dir():
                            continue
                    except OSError:
                        continue
                    p = os.path.join(se.path, SESSION_FILE)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    out.append((p, (st.st_mtime_ns, st.st_size)))
    out.sort(key=lambda x: x[0])
    return out


def session_files(home=None):
    return [p for p, _ in session_file_sigs(home)]


def _read_raw(path):
    # with 上下文：裸 open().read() 在解压/解析抛错时会把句柄留到 GC 才关，
    # 一次扫描几百个会话就可能顶到 fd 上限。
    with open(path, "rb") as fh:
        raw = fh.read()
    if path.endswith((".zstd", ".zst")):
        raw = _zdec(raw)
    return raw


_ORIG_READ_RAW = _read_raw


def _iter_raw_lines(path):
    """流式按行读取 .jsonl / .jsonl.zstd（峰值 ~1 MB）；单测 patch _read_raw 时自动回退兼容。"""
    if _read_raw is not _ORIG_READ_RAW:
        import io
        with io.BytesIO(_read_raw(path)) as stream:
            yield from stream
        return
    if path.endswith((".zstd", ".zst")):
        yield from _zlines(path)
        return
    with open(path, "rb") as fh:
        yield from fh


def _parse_json_bytes(line):
    if line.startswith(b"\xef\xbb\xbf"):
        line = line[3:]
    try:
        obj = _JDEC(line.decode("utf-8"))
    except Exception:
        try:
            obj = _JDEC(line.decode("utf-8", "replace"))
        except Exception:
            return {"_bad": 1}
    return obj if isinstance(obj, dict) else {"_bad": 1}


def rows(path, *, track_turns=False, ctx_events=False):
    want = _DSH_CTX_WANT_B if ctx_events else _WANT_B
    used = _DSH_CTX_USED_TYPES if ctx_events else _DSH_USED_TYPES
    type_rx = _DSH_TYPE_RX
    for raw_line in _iter_raw_lines(path):
        line = raw_line.strip()
        if not line:
            continue
        # 详情还需要看到不产块的边界、审批、重试和坏行。索引及 lean 仍用原来的预筛。
        if track_turns:
            yield _parse_json_bytes(line)
            continue
        # 优先在头 256 字节判顶层 type，免去对大行做多轮全行子串扫描。
        hb = line[:256] if len(line) > 256 else line
        i = hb.find(b'"type":"')
        if i >= 0 and hb.count(b"{", 0, i) == 1:
            v0 = i + 8
            v1 = hb.find(b'"', v0)
            if v1 > v0 and hb[v0:v1] not in used:
                continue
        else:
            tm = type_rx.search(hb)
            if tm is not None and hb.count(b"{", 0, tm.start()) == 1:
                if tm.group(1) not in used:
                    continue
            elif not any(k in line for k in want):
                continue
        yield _parse_json_bytes(line)


def _text(content):
    """message.content 可能是字符串或 [{type:'text',text:'…'}]。"""
    if isinstance(content, str):
        return content
    out = []
    for p in (content or []):
        if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str):
            out.append(p["text"])
    return "".join(out)


def _out_blocks(content):
    """answer.content → 输出块列表，与 gen_trace 的 call["out"] 同构。

    思考/推理块单列，正文合并成「回答」；空内容不产块，避免输出全文页出现空分段。
    """
    blocks = []
    if isinstance(content, str):
        txt = content.strip()
        return [{"kind": "assistant", "label": "回答", "text": txt}] if txt else blocks
    answer = []
    for p in (content or []):
        if not isinstance(p, dict):
            continue
        typ = str(p.get("type") or "")
        raw = p.get("text")
        if raw is None:
            raw = p.get("thinking") or p.get("reasoning")
        txt = raw if isinstance(raw, str) else ""
        if not txt.strip():
            continue
        if typ in ("thinking", "reasoning"):
            blocks.append({"kind": "thinking", "label": "思考", "text": txt})
        elif typ in ("text", ""):
            answer.append(txt)
    joined = "".join(answer).strip()
    if joined:
        blocks.append({"kind": "assistant", "label": "回答", "text": joined})
    return blocks


def _title(cands, cwd):
    for txt in cands:
        txt = (txt or "").strip()
        if not txt or (txt.startswith("<") and ">" in txt[:80]):
            continue
        first = " ".join(txt.split())
        return first[:40] + ("…" if len(first) > 40 else "")
    return os.path.basename((cwd or "").rstrip("/\\")) or "(无标题)"


_TURN_REASONS = {"completed": "completed", "error": "failed",
                 "aborted": "aborted", "interrupted": "aborted"}


class _TurnEvents:
    """DSH v4 的原生边界与最后一步。只保存索引，不把消息或错误正文放进 meta。

    参见 deepseek-ai/deepseek-harness 的 packages/core/session/src/types.ts
    和 packages/core/agent-loop/src/agent.ts。工具也可结束一轮，此时没有公开答复。
    """

    def __init__(self):
        self.events = []
        self.start = None
        self.last_turn = 0
        self.seeded = self.child = False
        self.seq = None

    def _can_reply(self):
        return (self.start is not None and self.reply_idx is not None and self.human and not self.child
                and not self.invalid and not self.pending and self.step is None)

    def finish(self):
        if self._can_reply():
            self.start.pop("idle_disabled", None)
        return self.events

    def _boundary(self, kind, data, tid, at, ts):
        event = dict(kind="unknown", turn_id=tid, basis=kind, at=at, ts=ts)
        if self.seq is not None:
            event["seq"] = self.seq
        self.events.append(event)
        if kind == "turn/start":
            self.start = event
            event.update(kind="start", idle_disabled=True)
            self.invalid = not tid or data["turn"] <= self.last_turn
            if tid:
                self.last_turn = max(self.last_turn, data["turn"])
            self.last_step = 0
            self.step_markers = False
            self.step = self.reply_idx = None
            self.human = False
            self.pending = set()
            return
        reason = data.get("reason")
        code = reason.get("kind") if isinstance(reason, dict) else None
        if self.start and tid == self.start["turn_id"] and not self.invalid and isinstance(code, str):
            event["kind"] = _TURN_REASONS.get(code, "unknown")
            if event["kind"] == "completed" and self._can_reply():
                event["reply_idx"] = self.reply_idx
        self.start = None

    def _assistant(self, data, step, at):
        msg = data.get("message") or {}
        blocks = msg.get("content")
        if not isinstance(blocks, list):
            return
        # ctx 的 _text() 只拼 type=text，推理和工具参数均不进入该块。
        visible = False
        safe = (not data.get("interrupted") and msg.get("role") == "assistant"
                and (msg.get("source") or {}).get("kind") == "model")
        for block in blocks:
            typ = block.get("type") if isinstance(block, dict) else None
            if typ == "tool-call":
                cid = block.get("id")
                if isinstance(cid, str) and cid:
                    self.pending.add((step, cid))
                else:
                    self.invalid = True
                safe = False
            elif typ == "text":
                text = block.get("text")
                if isinstance(text, str) and text.strip():
                    visible = True
            elif typ not in ("thinking", "reasoning"):
                safe = False
        if visible and safe:
            self.reply_idx = at

    def observe(self, row, at, ts):
        kind = row.get("type")
        data = row.get("data") if isinstance(row.get("data"), dict) else {}
        if kind == "session":
            self.seeded = bool(row.get("isSeeded"))
            self.child = row.get("origin") == "subagent" or bool(row.get("delegationDepth"))
            return
        if kind == "session/end-seed" and data.get("inherited") is True:
            # fork 可能嵌套，最后一个继承标记之前的轮次均属于祖先会话。
            self.events.clear()
            self.start = None
            self.seeded = False
        if self.seeded:
            return

        seq = row.get("seq")
        if type(seq) is not int or seq < 0:
            seq = None
        if self.start and (row.get("_bad") or (self.seq is not None and seq != self.seq + 1)):
            self.invalid = True
        self.seq = seq
        turn = data.get("turn")
        tid = str(turn) if type(turn) is int and turn > 0 else ""
        if kind in ("turn/start", "turn/end"):
            self._boundary(kind, data, tid, at, ts)
            return

        if not self.start:
            return
        # 压缩替换可能引用更早的轮次，不能认领为本轮的新输入、工具回执或答复。
        if isinstance(row.get("surfaceOp"), dict):
            self.reply_idx = None
            return
        if kind == "step/end":
            if self.step is None or tid != self.start["turn_id"] or data.get("step") != self.step:
                self.invalid = True
            self.step = None
            return
        if kind not in ("step/start", "assistant/message", "assistant/attempt", "user/message",
                        "tool/call", "tool/result", "approval/asked", "approval/decided",
                        "llm/retry", "llm/retry-started", "agent/inbox/spliced", "compaction/start",
                        "tool/ptc-dispatch-start", "command/run"):
            return
        # 每次新活动都淘汰旧候选。最后一步只有推理、被打断或以工具收尾时不能回退。
        self.reply_idx = None
        if kind == "user/message":
            source = data.get("source")
            if (row.get("surfaceOp") == "append" and isinstance(source, dict)
                    and ("turn" not in data or tid == self.start["turn_id"])
                    and source.get("kind") == "user" and data.get("role", "user") == "user"):
                self.human = True
                self.start.setdefault("user_idx", at)
            return
        if kind in ("approval/asked", "approval/decided"):
            aid = data.get("id")
            if not isinstance(aid, str) or not aid:
                self.invalid = True
            elif kind == "approval/asked":
                self.pending.add(("approval", aid))
            else:
                self.pending.discard(("approval", aid))
            return
        if kind not in ("step/start", "assistant/message", "tool/call", "tool/result"):
            return
        step = data.get("step")
        if (tid != self.start["turn_id"] or type(step) is not int or step < 1 or step < self.last_step
                or (kind == "step/start" and step == self.last_step)
                or (self.step_markers and kind != "step/start" and step != self.step)):
            self.invalid = True
            return
        self.last_step = step
        if kind == "step/start":
            if self.step is not None:
                self.invalid = True
            self.step_markers = True
            self.step = step
            return
        if kind == "assistant/message":
            if row.get("surfaceOp") == "append":
                self._assistant(data, step, at)
            return
        msg = data.get("message") if isinstance(data.get("message"), dict) else {}
        cid = data.get("callId") if kind == "tool/call" else msg.get("toolCallId")
        if not isinstance(cid, str) or not cid:
            self.invalid = True
        elif kind == "tool/call":
            self.pending.add((step, cid))
        elif (row.get("surfaceOp") == "append" and msg.get("role", "tool") == "tool"
              and (msg.get("source") or {}).get("callId", cid) == cid):
            self.pending.discard((step, cid))


def parse(path, keep_ctx=True, tokens=True, lean=False, bloom=None):
    """解析单个会话，返回 {ctx, calls, meta, title, sid, cwd, bad, depth}。

    keep_ctx=False 供 scan() / scan_one() 用：直接在字节层跳过 tool/result、
    多余 user/message 与常规 tool/call 的 json.loads，非常规行自动回退完整解析。"""
    meta = {"sid": "", "cwd": "", "depth": 0, "created": 0, "parent": ""}
    tracker = _TurnEvents() if keep_ctx and not lean else None
    title, first_user = "", ""
    ctx, calls, head = [], [], []
    nblocks = 0
    turn_no = 0
    bad = 0
    pending = []          # 本次回答之后出现的工具名，归到上一条调用
    tool_names = {}       # tool_call_id → 工具名，供 tool/result 的块标签复用
    last_tool = ""
    settled_by_cid = {}   # job/settled 的调用终态（可能先于或晚于 tool/result）
    result_blocks = {}    # shell tool/result 块 → 供迟到的 job/settled 回填
    compactions = []      # compact-checkpoint 替换消息产生的压缩边界
    visible_from = 0      # 当前可见上下文起点（最近一次压缩摘要块下标）

    def _turn_of(data):
        t = data.get("turn")
        if type(t) is int and t > 0:
            return t
        return turn_no or 1

    def close_pending():
        if pending and calls:
            prev = calls[-1]
            prev["_tools"] = (prev.get("_tools") or []) + pending[:]
        del pending[:]

    def _iter_events():
        nonlocal nblocks, last_tool
        if keep_ctx:
            for item in rows(path, track_turns=tracker is not None, ctx_events=True):
                yield item
            return
        want = _WANT_B
        used = _DSH_USED_TYPES
        type_rx = _DSH_TYPE_RX
        name_rx = _DSH_NAME_RX
        for raw_line in _iter_raw_lines(path):
            line = raw_line.strip()
            if not line:
                continue
            # 先在头 512 字节内做 O(1) 顶层 type 判定，免去对几十 KB tool/result 整行做 7 次子串扫描。
            if line.endswith(b"}"):
                hb = line[:512] if len(line) > 512 else line
                tm = type_rx.search(hb)
                if tm is not None and hb.count(b"{", 0, tm.start()) == 1:
                    typ_b = tm.group(1)
                    if typ_b not in used:
                        continue
                    if typ_b == b"tool/result":
                        nblocks += 1
                        continue
                    if typ_b == b"user/message" and first_user and len(head) >= 8:
                        nblocks += 1
                        continue
                    if typ_b == b"tool/call":
                        dp = hb.find(b'"data"')
                        if dp > 0:
                            nm = name_rx.search(hb, dp)
                            if nm is not None and hb.count(b"{", dp, nm.start()) == 1:
                                arg_p = hb.find(b'"arguments"', dp)
                                inp_p = hb.find(b'"input"', dp)
                                lim = min(x for x in (arg_p, inp_p, len(hb)) if x >= 0)
                                if nm.start() < lim:
                                    name = nm.group(1).decode("utf-8", "replace")
                                    pending.append(name or "?")
                                    if name:
                                        last_tool = name
                                    nblocks += 1
                                    continue
            elif not any(k in line for k in want):
                continue
            yield _parse_json_bytes(line)

    for d in _iter_events():
        ts = _ms(d.get("time") or d.get("createdAt"))
        if tracker is not None:
            tracker.observe(d, nblocks, ts)
        if d.get("_bad"):
            bad += 1
            continue
        t = d.get("type") or ""
        data = d.get("data") or {}

        if t == "session":
            meta["sid"] = str(d.get("id") or "")
            meta["cwd"] = d.get("cwd") or ""
            meta["depth"] = int(d.get("delegationDepth") or 0)
            meta["created"] = _ms(d.get("createdAt"))
            # 子代理会话的父级：事件顶层与 data 里都见过，两种写法都收。
            parent = (data.get("parentSessionId") or data.get("parentId")
                      or d.get("parentSessionId") or d.get("parentId"))
            if parent:
                meta["parent"] = str(parent)
            continue
        if t == "session/title":
            v = data.get("title")
            if isinstance(v, str) and v.strip():
                title = v.strip()
            continue
        if t == "turn/start":
            tn = data.get("turn")
            turn_no = tn if type(tn) is int and tn > 0 else turn_no + 1
            continue

        if t == "job/settled":
            if keep_ctx and not lean:
                tc = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
                info = _settled_info(data)
                for cid in (tc.get("callId"), tc.get("rootCallId")):
                    if not isinstance(cid, str) or not cid:
                        continue
                    settled_by_cid[cid] = info
                    rb = result_blocks.get(cid)
                    if rb is not None:
                        _apply_settled(rb, info)
            continue

        if t == "system/message":
            if keep_ctx:
                msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                txt = _text(msg.get("content"))
                if txt:
                    if lean and bloom is not None:
                        bloom.add(txt)
                    ctx.append({"k": "injected", "l": "系统提示", "n": len(txt),
                                "t": "" if lean else txt,
                                "c": "", "ts": ts, "e": _est(txt) if tokens else 0, "src": "dsh",
                                "turn": _turn_of(data)})
                    nblocks += 1
            continue

        if t == "user/message":
            txt = _text(data.get("content"))
            source = data.get("source")
            kind = source.get("kind") if isinstance(source, dict) else None
            checkpoint = kind == "compact-checkpoint"
            if kind is not None:
                # 只有生产者标明的 user 才是真实用户输入；model-selection、
                # time-context、skill-catalog、tool-jobs 等都是系统注入。
                is_inj = not checkpoint and kind != "user"
            else:
                # 缺 source 的旧格式 / 简化样例退回文本前缀判定。
                is_inj = txt.lstrip().startswith("<system-reminder")
            if not first_user and txt.strip() and not is_inj and not checkpoint:
                first_user = txt
            if (not keep_ctx or lean) and len(head) < 8 and not is_inj and not checkpoint:
                head.append(txt)
            if keep_ctx:
                if lean and bloom is not None and txt:
                    bloom.add(txt)
                if checkpoint:
                    # 压缩摘要以 user/message + surfaceOp replace 写入 surface，
                    # 摘要本身是之后的可见起点，旧块仍保留用于检索。
                    idx = len(ctx)
                    compactions.append({"at": idx, "ts": ts, "kind": "compaction",
                                        "chars": len(txt), "is_summary": True,
                                        "before_seq": len(calls)})
                    ctx.append({"k": "user", "l": "压缩摘要", "origin": "compact",
                                "n": len(txt), "t": "" if lean else txt, "c": "", "ts": ts,
                                "e": _est(txt) if tokens else 0, "src": "dsh",
                                "turn": _turn_of(data)})
                    visible_from = idx
                elif is_inj:
                    ctx.append({"k": "injected", "l": "系统提示", "n": len(txt),
                                "t": "" if lean else txt, "c": "", "ts": ts,
                                "e": _est(txt) if tokens else 0, "src": "dsh",
                                "turn": _turn_of(data)})
                else:
                    ctx.append({"k": "user", "l": "用户输入", "n": len(txt),
                                "t": "" if lean else txt, "c": "", "ts": ts,
                                "e": _est(txt) if tokens else 0, "src": "dsh",
                                "turn": _turn_of(data)})
            nblocks += 1
            continue

        if t == "assistant/message":
            # 上一条回答之后的 tool/call 属于那一次请求，先结算再开新的一条
            close_pending()
            msg = data.get("message") or {}
            src = msg.get("source") or {}
            model = str(src.get("model") or "")
            txt = _text(msg.get("content"))
            if keep_ctx and not lean:
                out = _out_blocks(msg.get("content"))
            else:
                out = []
                if keep_ctx and bloom is not None:
                    # lean 摘要路径丢弃 out 节省常驻内存，但 thinking/reasoning 仍须入 Bloom/倒排，
                    # 否则带 scope=all/outputs 的搜索会出现假阴性。
                    for ob in _out_blocks(msg.get("content")):
                        if ob.get("text"):
                            bloom.add(ob["text"])
            u = data.get("usage") or {}
            if u:
                ip = int(u.get("inputTokens") or 0)
                op = int(u.get("outputTokens") or 0)
                cr = int(u.get("cacheReadTokens") or 0)
                cw = int(u.get("cacheWriteTokens") or 0)
                calls.append({"pin": ip + cr + cw, "hit": cr, "pout": op,
                              "ts": ts, "model": model, "ctxN": nblocks,
                              "turn": _turn_of(data), "tool": "", "out": out,
                              "vf": visible_from})
            elif out and calls:
                # 无 usage 的流式分片没有独立调用：并到上一条，别丢输出全文。
                calls[-1].setdefault("out", []).extend(out)
            if keep_ctx and txt:
                if lean and bloom is not None:
                    bloom.add(txt)
                if not lean and calls:
                    for segment in out:
                        if segment["kind"] == "assistant":
                            segment["idx"] = len(ctx)
                ctx.append({"k": "assistant", "seq": len(calls) or None, "l": "助手回复", "n": len(txt),
                            "t": "" if lean else txt,
                            "c": model[:120], "ts": ts, "e": _est(txt) if tokens else 0, "src": "dsh",
                            "turn": _turn_of(data)})
            if txt:
                nblocks += 1
            continue

        if t == "tool/call":
            name = str(data.get("name") or data.get("tool") or "")
            pending.append(name or "?")
            if name:
                last_tool = name
                tid = str(data.get("callId") or data.get("toolCallId")
                          or data.get("toolUseId") or data.get("id") or "")
                if tid:
                    tool_names[tid] = name
            if keep_ctx:
                # 真实 DSH 用 data.arguments（已经是 JSON 字符串）；测试样例
                # 里的 data.input 是简化写法。两种都收，别把参数写成 "{}"。
                arg = data.get("arguments")
                if arg is None:
                    arg = data.get("input")
                txt = arg if isinstance(arg, str) else json.dumps(arg or {}, ensure_ascii=False)
                ctx.append({"k": "tool_call", "l": "工具参数 · %s" % name, "n": len(txt),
                            "tool": name, "cid": tid if name else "", "seq": len(calls) or None,
                            "t": txt, "c": "", "ts": ts,
                            "e": _est(txt) if tokens else 0, "src": "dsh",
                            "turn": _turn_of(data)})
            nblocks += 1
            continue

        if t == "tool/result":
            # 真实 DSH 把工具返回放在 data.message.content（message 里还带
            # source.callId / toolCallId），data 顶层没有 content；测试样例里
            # 那种 data.content 是简化写法，两种都要认，否则全文全是 "{}"。
            result = data.get("message") if isinstance(data.get("message"), dict) else data
            if isinstance(result.get("content"), str):
                txt = result["content"]
            elif isinstance(result.get("content"), list):
                txt = _text(result["content"])
            elif isinstance(result.get("content"), dict):
                txt = json.dumps(result["content"], ensure_ascii=False)
            else:
                txt = _text(((data.get("message") or {}).get("content"))) \
                    if isinstance(data.get("message"), dict) else ""
            # callId 在事件顶层、data 顶层、以及 message.source/toolCallId 都出现过；
            # 全收，工具名才能从 tool/call 准确认领，而不是退回 last_tool 猜。
            src = result.get("source") or {}
            tid = str(data.get("callId") or data.get("toolCallId")
                      or data.get("toolUseId") or data.get("id")
                      or result.get("callId") or result.get("toolCallId")
                      or src.get("callId") or src.get("toolCallId") or "")
            tname = tool_names.get(tid) or last_tool
            if keep_ctx:
                if lean:
                    if bloom is not None and txt:
                        bloom.add(txt)
                    ctx.append({"k": "tool_result", "tool": tname, "cid": tid,
                                "l": ("工具返回 · %s" % tname) if tname else "工具返回",
                                "n": len(txt), "t": "",
                                "c": "", "ts": ts,
                                "e": _est(txt) if tokens else 0, "src": "dsh",
                                "turn": _turn_of(data)})
                else:
                    from core.events import exit_code, is_shell
                    rblk = {"k": "tool_result", "tool": tname, "cid": tid,
                            "exit_code": exit_code(data),
                            "l": ("工具返回 · %s" % tname) if tname else "工具返回",
                            "n": len(txt), "t": txt,
                            "c": "", "ts": ts,
                            "e": _est(txt) if tokens else 0, "src": "dsh",
                            "turn": _turn_of(data)}
                    err = data.get("error")
                    is_err = (result.get("isError") is True or data.get("isError") is True
                              or bool(err))
                    if is_err:
                        rblk["tool_status"] = "error"
                        if isinstance(err, dict) and err.get("code"):
                            rblk["tool_error_code"] = str(err["code"])
                    elif not is_shell(tname) and result.get("isError") is False:
                        # DSH 原生 message.isError=false 是工具无错返回的明确标记；
                        # shell 工具成败仍由下方退出码/settled 决定，不在这里标。
                        rblk["tool_ok"] = True
                    if is_shell(tname):
                        code, sig, running = _marker_status(txt)
                        if not is_err:
                            if sig:
                                rblk["exit_signal"] = sig
                                rblk["tool_status"] = "canceled"
                            elif running:
                                rblk["running_result"] = True
                            elif code is not None:
                                rblk["exit_code"] = code
                        if tid:
                            info = settled_by_cid.get(tid)
                            if info is not None:
                                _apply_settled(rblk, info)
                            result_blocks[tid] = rblk
                    ctx.append(rblk)
            nblocks += 1
            continue

    close_pending()
    for c in calls:
        names = c.pop("_tools", None)
        if names:
            seen, keep = set(), []
            for n in names:
                if n and n not in seen:
                    seen.add(n)
                    keep.append(n)
            c["tool"] = ", ".join(keep[:3])

    sid = meta["sid"] or os.path.basename(os.path.dirname(path)).replace("session-", "")
    if tracker is not None:
        meta["_turn_events"] = tracker.finish()
    if compactions:
        meta["_compactions"] = compactions
    cwd = meta["cwd"]
    cands = ([first_user] if first_user else []) + (
        head if (not keep_ctx or lean) else [b["t"] for b in ctx
                                             if b["k"] == "user" and b.get("origin") != "compact"])
    return {"ctx": ctx, "calls": calls, "meta": meta, "sid": sid, "cwd": cwd,
            "title": title or _title(cands, cwd),
            "bad": bad, "depth": meta["depth"], "parent": meta["parent"]}


def _parse_cached(p):
    try:
        st = os.stat(p)
    except OSError:
        return None
    global _PARSED_PRUNE_AT
    key = (st.st_mtime_ns, st.st_size)
    hit = _PARSED.get(p)
    if hit and hit[0] == key:
        return hit[1]
    r = parse(p, keep_ctx=False)
    _PARSED[p] = (key, r)
    if len(_PARSED) > _PARSED_PRUNE_AT:          # 动态抬高水位，避免超过 4096 文件时退化为 O(N^2)
        live = set(session_files())
        for k in [k for k in _PARSED if k not in live]:
            _PARSED.pop(k, None)
        _PARSED_PRUNE_AT = max(4096, len(_PARSED) * 2)
    return r


def _summary(path, r, mtime):
    cs = [c for c in r["calls"] if c["pin"]]
    pin = sum(c["pin"] for c in cs)
    hit = sum(c["hit"] for c in cs)
    pout = sum(c["pout"] for c in cs)
    models, days, day_models, daily, turns = {}, {}, {}, {}, set()
    for c in cs:
        m = c["model"]
        if m and c["pin"]:
            models[m] = models.get(m, 0) + c["pin"]
        add_day_usage(days, day_models, daily, day_key(c["ts"]), m, c["pin"], c["hit"], c["pout"])
        if c["turn"]:
            turns.add(c["turn"])
    return {
        "path": "dsh://" + r["sid"], "id": "dsh-" + r["sid"],
        "ai": r["title"], "turns": len(turns), "calls": len(cs),
        "credit": 0, "pin": pin, "pout": pout, "hit": hit,
        "miss": pin - hit, "rate": (hit / pin) if pin else 0,
        "models": models, "votes": {k: {k: v} for k, v in models.items()},
        "days": days, "day_models": day_models, "_day_usage": daily,
        "agent": "DSH",          # 子代理由 is_sub 标注，列表里显示「子代理 · DSH」
        "is_sub": 1 if r["depth"] > 0 else 0,
        # subagent_relations() 用子会话 root 去父会话 agent_reqs 里找精确对照键。
        # DSH 事件流没有 Agent function_call，父会话用自身 sid 作为对照键。
        "root": (r.get("parent") or "") if r["depth"] > 0 else "",
        "first_ts": r["calls"][0]["ts"] if r["calls"] else 0,
        "agent_calls": [],
        "agent_reqs": [r["sid"]] if r["sid"] else [],
        "skipped": r["bad"], "meta_ok": True,
        "ws": r["cwd"] or "(未知工作区)", "src": "dsh",
        "raw_calls": len(r["calls"]), "file": path, "mtime": mtime,
    }


def scan_one(path):
    """子进程单文件扫描：解析单个 DSH 会话文件并返回摘要字典（可 pickle）。"""
    try:
        st = os.stat(path)
        r = parse(path, keep_ctx=False)
        return _summary(path, r, st.st_mtime)
    except Exception:
        return None


def scan(home=None):
    out = []
    for p, fsig in session_file_sigs(home):
        try:
            hit = _PARSED.get(p)
            if hit and hit[0] == fsig:
                r = hit[1]
            else:
                r = parse(p, keep_ctx=False)
                _PARSED[p] = (fsig, r)
        except Exception as e:
            print("token-trace: 跳过 %s（%s: %s）" % (p, type(e).__name__, e))
            continue
        if r is None:
            continue
        out.append(_summary(p, r, fsig[0] / 1e9))
    if len(_PARSED) > 4096:
        live = {p for p, _ in session_file_sigs(home)}
        for k in [k for k in _PARSED if k not in live]:
            _PARSED.pop(k, None)
    return out


def build(path, file_hint=None, tokens=True, lean=False, bloom=None):
    """伪路径 dsh://<sid> → (ctx, calls, meta, turns)。"""
    sid = path.split("://", 1)[1]
    cand = []
    if file_hint and os.path.isfile(file_hint):
        cand = [file_hint]
    else:
        files = session_files()
        # 文件名固定是 session.v4.jsonl.zstd，sid 在父目录 session-<id> 里。
        # 旧写法按 basename 过滤永远落空，每次都解压全库日志。
        cand = [p for p in files
                if sid in os.path.basename(os.path.dirname(p)) or sid in os.path.basename(p)] or files
    cand_bloom = bloom if len(cand) == 1 else None
    cand_lean = lean if (cand_bloom is not None or bloom is None) else False
    for p in cand:
        try:
            if tokens and not cand_lean and cand_bloom is None:
                r = parse(p, keep_ctx=True)
            else:
                r = parse(p, keep_ctx=True, tokens=tokens, lean=cand_lean, bloom=cand_bloom)
        except Exception:
            continue
        if r["sid"] != sid:
            continue
        cs = r["calls"]
        for i, c in enumerate(cs):
            c.setdefault("seq", i + 1)
            c.setdefault("out", [])
            c.setdefault("vf", 0)
            c.setdefault("credit", 0)
            c.setdefault("src", "dsh")
        turns = sorted({c["turn"] for c in cs if c["turn"]})
        meta = {"aiTitle": r["title"], "_compactions": r["meta"].get("_compactions", []),
                "_skipped_lines": r["bad"]}
        if not lean:
            meta["_turn_events"] = r["meta"]["_turn_events"]
        return r["ctx"], cs, meta, turns
    if file_hint:
        return build(path, file_hint=None, tokens=tokens, lean=lean, bloom=bloom)
    raise KeyError("dsh session not found: " + sid)


if __name__ == "__main__":
    ss = scan()
    print("会话 %d  调用 %d  pin %s  hit %s  pout %s"
          % (len(ss), sum(s["calls"] for s in ss), format(sum(s["pin"] for s in ss), ","),
             format(sum(s["hit"] for s in ss), ","), format(sum(s["pout"] for s in ss), ",")))
