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
import base64
import binascii
import collections
import glob
import hashlib
import io
import json
import os
import re
import threading
import time

try:                                  # 作为包导入（gen_trace / trace_server）
    from ._zstd import iter_lines_raw as _zlines
except ImportError:                   # 直接运行本文件自测
    from _zstd import iter_lines_raw as _zlines

try:
    from core.text import (add_day_usage, cjk_count as _cjk_count, est_tokens as _est, _ms,
                           day_key as _day_key, strip_image_payloads,
                           _decode_img_dims, _img_meta_bytes)
except ImportError:
    try:
        from ..core.text import (add_day_usage, cjk_count as _cjk_count, est_tokens as _est, _ms,
                                 day_key as _day_key, strip_image_payloads,
                                 _decode_img_dims, _img_meta_bytes)
    except ImportError:
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from core.text import (add_day_usage, cjk_count as _cjk_count, est_tokens as _est, _ms,
                               day_key as _day_key, strip_image_payloads,
                               _decode_img_dims, _img_meta_bytes)

_CODEX_SYS_TAGS = (
    "environment_context",
    "user_instructions",
    "permissions_instructions",
    "permissions instructions",
    "model_instructions",
    "collaboration_mode",
    "skills_instructions",
    "command_sessions",
    "codex_apps_client_time_context",
    "turn_aborted",
    "in-app-browser-context",
    "external_codex_apps_open_page",
    "context",
    "file",
    "files",
    "recommended_plugins",
)
_CODEX_TAG_RE = re.compile(
    r"^<\s*(?:" + "|".join(_CODEX_SYS_TAGS) + r")(?:\s|>)", re.I)
_CODEX_INJ_PREFIXES = (
    "# AGENTS.md instructions",
    "# Files mentioned by the user:",
    "# Files pasted by the user:",
    # Guardian 自动审查子会话注入的历史回放（"The following is the Codex agent history ..."），不是真人输入
    "The following is the Codex agent history",
)


def _sub_thread_kind(pl):
    """返回子线程类别：'guardian' / 'thread_spawn' / 'subagent' / ''（主线程）。"""
    if not _is_sub_thread(pl):
        return ""
    source = pl.get("source")
    sub = source.get("subagent") if isinstance(source, dict) else None
    spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
    if pl.get("thread_source") == "guardian_review" or (isinstance(sub, dict) and sub.get("other") == "guardian"):
        return "guardian"
    if pl.get("thread_source") == "subagent" or isinstance(spawn, dict) or pl.get("parent_thread_id"):
        return "thread_spawn"
    return "subagent"


def _is_sub_thread(pl):
    """是否为非主线程的子会话/审查会话（Guardian、thread_spawn 或与 session_id 不同的当前线程）。

    session_meta.session_id 在子线程里存的是根/父会话线程 ID，不能据此当作主线程分片合并用量；
    主线程自身的 resume 分片 thread_source 仍为 user/None，且 id（若有）等于 session_id、无 parent_thread_id。
    """
    source = pl.get("source")
    sub = source.get("subagent") if isinstance(source, dict) else None
    if isinstance(sub, dict):
        return True
    if pl.get("thread_source") in ("subagent", "guardian_review"):
        return True
    if pl.get("parent_thread_id"):
        return True
    sid = pl.get("session_id")
    tid = pl.get("id")
    if tid and sid and tid != sid:
        return True
    return False


_REASONING_TYPE_RX = re.compile(rb'"type"[ \t]*:[ \t]*"reasoning"')
_JSON_WS = b" \t\r\n"


def _reasoning_summary_text(pl):
    """提取 reasoning 的可见 summary 文本（不碰服务端加密的 encrypted_content）。"""
    s = pl.get("summary")
    if not isinstance(s, list):
        return ""
    parts = []
    for it in s:
        if isinstance(it, dict):
            t = it.get("text")
            if isinstance(t, str) and t.strip():
                parts.append(t.strip())
    return "\n".join(parts)


def _skip_json_ws(buf, pos, limit):
    while pos < limit and buf[pos] in _JSON_WS:
        pos += 1
    return pos


def _find_json_key(buf, key_tok, start=0, end=None):
    """定位位于对象键位置（前导 '{' 或 ','、后跟 ':'）的 key_tok，返回 ':' 后索引或 -1。"""
    limit = len(buf) if end is None else end
    klen = len(key_tok)
    pos = buf.find(key_tok, start, limit)
    while pos >= 0:
        b = pos - 1
        while b >= 0 and buf[b] in _JSON_WS:
            b -= 1
        if b >= 0 and buf[b] in (123, 44):  # '{' or ','
            a = _skip_json_ws(buf, pos + klen, limit)
            if a < limit and buf[a] == 58:  # ':'
                return a + 1
        pos = buf.find(key_tok, pos + klen, limit)
    return -1


def _json_str_value_span(buf, key_tok, start=0, end=None):
    """字节级定位 JSON 字符串字段值（不含两端引号），返回 (val_start, val_end) 或 None。"""
    limit = len(buf) if end is None else end
    after_colon = _find_json_key(buf, key_tok, start, limit)
    if after_colon < 0:
        return None
    p = _skip_json_ws(buf, after_colon, limit)
    if p >= limit or buf[p] != 34:  # '"'
        return None
    vs = p + 1
    q = vs
    while q < limit:
        nxt = buf.find(b'"', q, limit)
        if nxt < 0:
            return None
        bs = nxt - 1
        while bs >= vs and buf[bs] == 92:
            bs -= 1
        if ((nxt - 1 - bs) & 1) == 0:
            return vs, nxt
        q = nxt + 1
    return None


def _reasoning_summary_bounds(buf, limit=None):
    """定位 reasoning 行中 payload.summary 数组的 (arr_start, arr_end)（含 []），失败返回 None。"""
    end = len(buf) if limit is None else limit
    after_colon = _find_json_key(buf, b'"summary"', 0, min(end, 1024))
    if after_colon < 0:
        return None
    p = _skip_json_ws(buf, after_colon, end)
    if p >= end or buf[p] != 91:  # '['
        return None
    arr_start = p
    depth = 1
    p += 1
    n = len(buf)
    while p < n and depth > 0:
        c = buf[p]
        if c == 34:  # '"'
            p += 1
            while p < n:
                q = buf.find(b'"', p, n)
                if q < 0:
                    return None
                bs = q - 1
                while bs >= p and buf[bs] == 92:
                    bs -= 1
                if ((q - 1 - bs) & 1) == 0:
                    p = q + 1
                    break
                p = q + 1
            continue
        if c == 91:  # '['
            depth += 1
        elif c == 93:  # ']'
            depth -= 1
        p += 1
    if depth != 0:
        return None
    return arr_start, p


def _is_empty_reasoning_summary(buf):
    """判断 reasoning 行头部 summary 是否为明确空数组 []（可零解码跳过）。"""
    limit = min(len(buf), 1024)
    after_colon = _find_json_key(buf, b'"summary"', 0, limit)
    if after_colon < 0:
        return False
    p = _skip_json_ws(buf, after_colon, limit)
    if p >= limit or buf[p] != 91:  # '['
        return False
    p = _skip_json_ws(buf, p + 1, limit)
    if p >= limit or buf[p] != 93:  # ']'
        return False
    nxt = _skip_json_ws(buf, p + 1, limit)
    return nxt < limit and buf[nxt] in (44, 125)  # ',' or '}'


def _reasoning_summary_slice(buf):
    """只提取 reasoning 行的 summary 数组字节片；结构异常时剥离 encrypted_content 后返回剩余字节。"""
    bounds = _reasoning_summary_bounds(buf)
    if bounds is not None:
        return buf[bounds[0]:bounds[1]]
    span = _json_str_value_span(buf, b'"encrypted_content"')
    if span is not None and span[1] > span[0]:
        return buf[:span[0]] + buf[span[1]:]
    return buf


def _is_injected_user(txt):
    s = txt.lstrip()
    return bool(_CODEX_TAG_RE.match(s)) or s.startswith(_CODEX_INJ_PREFIXES)

CODEX_HOME = os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))


# 常见 rollout 行一次正则同时读出顶层 type 与可选的 payload.type，
# 避免 token_usage_record / world_state / turn_context 等无 payload.type 的行回退二次匹配。
_FAST_RECORD_RX = re.compile(
    rb'^\{"timestamp":"[0-9TZ+:.-]+",(?:"[a-z_]+":[0-9]+,)?"type":"([a-z_]+)"'
    rb'(?:,"payload":\{"type":"([a-z_]+)")?')
_NONSTR_FIELD_RX = re.compile(rb'"(?:output|arguments|input)"\s*:\s*[\[{]')
_FAST_TYPE_RX = re.compile(rb'"type"\s*:\s*"([a-zA-Z0-9_-]+)"')
_FAST_ROLE_RX = re.compile(rb'"role"\s*:\s*"([a-zA-Z0-9_-]+)"')
_FAST_NAME_RX = re.compile(rb'"name"\s*:\s*"([^"\\]+)"')
_FAST_CID_RX = re.compile(rb'"call_id"\s*:\s*"([^"\\]+)"')
_FAST_SID_RX = re.compile(rb'"(?:session_id|id)":"([^"\\]+)"')
_FAST_TS_RX = re.compile(rb'"timestamp"\s*:\s*(?:"([^"\\]*)"|(\d+(?:\.\d+)?))')
_FAST_MODEL_RX = re.compile(rb'"model"\s*:\s*"([^"\\]+)"')
_JSON_ENC_STR = json.encoder.c_encode_basestring
_RESPONSE_BLOCK_TYPES = frozenset((
    b"message", b"agent_message", b"function_call", b"custom_tool_call",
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


def _record_types(head):
    """返回顶层类型、直接 payload 类型和后续字段起点。嵌套字段不作判据。"""
    match = _FAST_RECORD_RX.match(head)
    if match:
        top_t, pay_t = match[1], match[2]
        if pay_t is not None:
            return top_t, pay_t, match.end()
        if top_t != b"event_msg" and top_t != b"response_item":
            return top_t, None, 0
    p = head.find(b'"payload"')
    if p <= 0:
        return None, None, 0
    top = _FAST_TYPE_RX.search(head, 0, p)
    if top is None or head.count(b"{", 0, top.start()) != 1:
        return None, None, 0
    top_t = top[1]
    if top_t != b"event_msg" and top_t != b"response_item":
        return top_t, None, 0
    payload = _FAST_TYPE_RX.search(head, p)
    if payload is None or head.count(b"{", p, payload.start()) != 1:
        return top_t, None, 0
    return top_t, payload[1], payload.end()


def _lean_output_metrics(obj, bloom):
    """lean=True 时免拼整份 json.dumps(list)，直接算精确长度、token 估算并喂给 bloom。

    仅处理标准 [{"type":"input_text","text":str}, ...] 形状；其余回退 json.dumps。
    """
    enc = _JSON_ENC_STR
    if enc is None or type(obj) is not list:
        return None
    if not obj:
        return 2, 1
    total_len = 2 * len(obj)
    cjk_total = 0
    texts = []
    encoded = [] if bloom is not None else None
    for it in obj:
        if type(it) is not dict or len(it) != 2 or it.get("type") != "input_text":
            return None
        t = it.get("text")
        if type(t) is not str:
            return None
        # json.dumps({"type": "input_text", "text": s}, ensure_ascii=False) 固定包装占 32 字符。
        # c_encode_basestring 保留全部非 ASCII 码位不转义，因此 CJK 数量与编码后完全一致。
        et = enc(t)
        total_len += 32 + len(et)
        texts.append(t)
        if encoded is not None:
            encoded.append(et)
    # 非 lean 路径存入的是 json.dumps 文本（\n/\t/\r 会转义为字面 \\n/\\t/\\r），
    # bloom 必须喂入编码后的 et，避免检索转义边界词时产生假阴性。
    if bloom is not None:
        bloom.add('{"type": "input_text", "text": ""}')
        for et in encoded:
            bloom.add(et)
    for t in texts:
        if t and not t.isascii():
            cjk_total += _cjk_count(t)
    if cjk_total == 0:
        return total_len, (total_len + 3) // 4
    return total_len, cjk_total + (total_len - cjk_total + 3) // 4


_JSON_CTRL_BYTES = bytes(range(32))
_OUTPUT_PTYPES = ("function_call_output", "custom_tool_call_output")


def _fast_output_row(raw, need_text, want_est):
    """lean 详情的工具返回快路径：仅对无歧义字符串 output 跳过整行 json.loads。

    覆盖两类常见形状（其余含 \\" / \\t / \\u / 嵌套或重复键 / 非字符串 / 异常编码时
    立即返回 None，零重复扫描回退 C json.loads）：
      1. 纯字符（无 \\ 与 "、无控制字节）：need_text=False 且 ASCII 时零解码计长。
      2. 仅含 \\n 转义（replace(b"\\n", b"") 后无 \\ 与 "、无控制字节）：C 层替换/计长。
    """
    e = len(raw)
    while e > 0 and raw[e - 1] in _JSON_WS:
        e -= 1
    vs = -1
    ve = -1
    # 常见形状：output 位于 payload 末尾（"}} 结尾），O(1) 定位右边界，避开 Python 转义扫描循环。
    if e >= 16 and raw[e - 3:e] == b'"}}':
        p = raw.find(b'"output":"', 0, min(e, 512))
        if p > 0 and raw[p - 1] in (44, 123) and p + 10 <= e - 3:
            vs = p + 10
            ve = e - 3
    if vs < 0:
        # 非末尾字段：仅在整行不含 \" 时才用 _json_str_value_span，防止密集转义触发 Python 循环。
        if raw.find(b'\\"') >= 0:
            return None
        span = _json_str_value_span(raw, b'"output"')
        if span is None:
            return None
        vs, ve = span
    seg = raw[vs:ve]
    has_bs = b"\\" in seg
    if has_bs:
        # b"\\\\n".replace(b"\\n", b"") 会残留 b"\\"，因此 b"\\" not in s 严格保证只含独立 \\n。
        s = seg.replace(b"\\n", b"")
        if b"\\" in s or b'"' in s or len(s.translate(None, _JSON_CTRL_BYTES)) != len(s):
            return None
    else:
        if b'"' in seg or len(seg.translate(None, _JSON_CTRL_BYTES)) != len(seg):
            return None
        s = seg
    red = raw[:vs] + raw[ve:]
    # 未转义的 "output" 只可能是键或整值；恰好一处且 payload.output 为空串，
    # 且剥离后不含 \u 转义（排除 \u006futput 等键名变形与字段编码歧义），
    # 才能确定剥离的正是 payload.output 本身（排除 metadata.output 等嵌套同名键与重复键）。
    if red.count(b'"output"') != 1 or b"\\u" in red:
        return None
    try:
        d = _JDEC(red.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if type(d) is not dict or d.get("type") != "response_item":
        return None
    pl = d.get("payload")
    if type(pl) is not dict or pl.get("output") != "" or pl.get("type") not in _OUTPUT_PTYPES:
        return None
    if not need_text and s.isascii():
        n = len(s) + (len(seg) - len(s)) // 2 if has_bs else (ve - vs)
        d["_fo"] = (n, (n + 3) // 4 if want_est else 0, None)
        return d
    try:
        txt = seg.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if has_bs:
        txt = txt.replace("\\n", "\n")
    d["_fo"] = (len(txt), _est(txt) if want_est else 0, txt)
    return d


def peek_sid(path):
    """快速读取 rollout 首行 session_meta 的 session_id（失败返回 None）。"""
    try:
        if path.endswith(".zst"):
            line = next(_zlines(path), b"")
        else:
            with open(path, "rb") as fh:
                line = fh.readline(1024)
        if not line or b'"session_meta"' not in line[:160]:
            return None
        # session_meta 常携带 >8 KB 指令正文，直接用正则提取头部 session_id / id，免整行解码。
        m = _FAST_SID_RX.search(line[:512])
        if m:
            return m[1].decode("utf-8", "replace")
        if path.endswith(".zst"):
            d = _JDEC(line.lstrip(b"\xef\xbb\xbf").decode("utf-8", "replace"))
        else:
            with open(path, "rb") as fh:
                full = fh.readline()
            d = _JDEC(full.lstrip(b"\xef\xbb\xbf").decode("utf-8", "replace"))
        if isinstance(d, dict) and d.get("type") == "session_meta":
            pl = d.get("payload") or {}
            sid = pl.get("session_id") or pl.get("id")
            if isinstance(sid, str) and sid:
                return sid
    except Exception:
        return None
    return None


_FAST_TID_RX = re.compile(rb'"id":"([^"\\]+)"')
_FAST_TSRC_RX = re.compile(rb'"thread_source":"([^"\\]+)"')
_FAST_PTID_RX = re.compile(rb'"parent_thread_id":"([^"\\]+)"')


def peek_deep_key(path):
    """快速判定 rollout 的 deep 单遍归属键：主线程 'main:<sid>'、子代理 'sub:<tid>'、Guardian 返回 None。"""
    try:
        if path.endswith(".zst"):
            line = next(_zlines(path), b"")
        else:
            with open(path, "rb") as fh:
                line = fh.readline(2048)
        if not line or b'"session_meta"' not in line[:160]:
            return None
        bi = line.find(b'"base_instructions"')
        if bi > 0:
            head = line[:bi]
            m_tsrc = _FAST_TSRC_RX.search(head)
            tsrc = m_tsrc[1] if m_tsrc else b""
            if (tsrc == b"guardian_review" or b'"other":"guardian"' in head
                    or b'"other": "guardian"' in head):
                return None
            m_sid = _FAST_SID_RX.search(head)
            m_tid = _FAST_TID_RX.search(head)
            sid = m_sid[1].decode("utf-8", "replace") if m_sid else ""
            tid = m_tid[1].decode("utf-8", "replace") if m_tid else ""
            if (tsrc == b"subagent" or b'"thread_spawn"' in head
                    or _FAST_PTID_RX.search(head)):
                if os.environ.get("_TT_SKIP_SUBAGENTS") == "1":
                    return None
                return ("sub:" + (tid or sid)) if (tid or sid) else None
            if sid:
                return "main:" + sid
        if path.endswith(".zst"):
            d = _JDEC(line.lstrip(b"\xef\xbb\xbf").decode("utf-8", "replace"))
        else:
            with open(path, "rb") as fh:
                full = fh.readline()
            d = _JDEC(full.lstrip(b"\xef\xbb\xbf").decode("utf-8", "replace"))
        if isinstance(d, dict) and d.get("type") == "session_meta":
            pl = d.get("payload") or {}
            sk = _sub_thread_kind(pl)
            if sk == "guardian":
                return None
            sid = pl.get("session_id") or pl.get("id") or ""
            tid = pl.get("id") if isinstance(pl.get("id"), str) else ""
            if sk:
                if os.environ.get("_TT_SKIP_SUBAGENTS") == "1":
                    return None
                return ("sub:" + (tid or sid)) if (tid or sid) else None
            return ("main:" + sid) if isinstance(sid, str) and sid else None
    except Exception:
        return None
    return None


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
            raw = strip_image_payloads(raw)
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
    with open(path, "rb") as stream:
        first = True
        for raw in stream:
            raw = strip_image_payloads(raw)
            if first:
                first = False
                if raw.startswith(b"\xef\xbb\xbf"):
                    raw = raw[3:]
            line = raw.decode("utf-8", "replace")
            if line.isspace():
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                row = None
            yield row if isinstance(row, dict) else {"_bad": 1}


_BLOCK_KIND = {
    "message": None,                      # 按 role 再判
    "agent_message": "injected",
    "function_call_output": "tool_result",
    "custom_tool_call_output": "tool_result",
    "function_call": "tool_call",
    "custom_tool_call": "tool_call",
}


_IMAGE_TYPES = frozenset(("input_image", "image", "image_url"))


def _is_image_item(it):
    return isinstance(it, dict) and (it.get("type") in _IMAGE_TYPES or "_tt_img" in it)


def _img_placeholder(it):
    """图片占位文本：只含格式/尺寸/大小等短元信息，绝不读取 image_url/base64。"""
    meta = it.get("_tt_img")
    if not (isinstance(meta, str) and meta):
        # 兼容 OpenAI Chat Completions 嵌套格式：{"type":"image_url","image_url":{"_tt_img":"..."}}
        nested = it.get("image_url")
        if isinstance(nested, dict):
            meta = nested.get("_tt_img")
    if isinstance(meta, str) and meta:
        return "[图片 %s]" % meta
    return "[图片]"


def _text(pl):
    """message 的 content 可能是 str 或 [{type,text}]；图片项用短占位保留语义。"""
    c = pl.get("content")
    if isinstance(c, str):
        return c
    out = []
    for it in (c or []):
        if isinstance(it, dict):
            if _is_image_item(it):
                out.append(_img_placeholder(it))
            else:
                out.append(it.get("text") or it.get("input_text") or "")
    return "".join(out)


_JDEC = json.JSONDecoder().decode


def parse(path, keep_ctx=True, tokens=True, lean=False, bloom=None, *, turn_index=False, reply_key=None,
          message_keys=None, keep_outputs=True, _start_offset=0, _init_state=None, _ckpt_out=None,
          _ckpt_every=0):
    """解析单个 rollout，返回会话摘要 + ctx + calls，字段与 gen_trace 对齐。

    keep_ctx=False 供 scan() 用：只数块、只留少量 user 文本做标题，不构造
    完整块列表；对 function_call_output / reasoning / 非前 8 条 user 的
    message / 带简单 name 的 function_call 跳过整行 json.loads（实测提速 10x+），
    任何非常规行自动回退到完整 json.loads 保证零漂移。

    keep_outputs=False：保留完整 ctx 与 calls（配对、压缩标记不变），但不收集
    calls[].out（思考摘要与助手回复副本），reasoning 行与 lean 一样在字节层跳过。

    lean=True 且 keep_ctx=True 时，纯字符串 output 的 function_call_output /
    custom_tool_call_output 行只解码去掉 output 后的短行，output 字符串单独计长
    （无转义 ASCII 且无 bloom 时零解码），结构不确定时回退整行 json.loads。

    _ckpt_out 收集行边界检查点（offset/state）；_ckpt_every>0 时另按字节间隔在
    _ckpt_out["marks"] 追加 (offset, state)，供跨分片前缀复用。
    """
    from core.events import command, exit_code, is_shell
    # 守候跨分片时只需要事件边界和消息指纹。沿用同一读行器和计块规则，
    # 不把多份重放历史、工具返回和正文放进详情缓存。
    if turn_index:
        keep_ctx = False
    if _init_state is not None:
        meta = dict(_init_state["meta"])
        model = _init_state["model"]
        head = [dict(h) for h in _init_state["head"]]
        nblocks = _init_state["nblocks"]
        has_fresh = [bool(_init_state["has_fresh"])]
        pending = list(_init_state["pending"])
        markers = [dict(m) for m in _init_state["markers"]]
        enc_stats = list(_init_state["enc_stats"])
        reset_pending = bool(_init_state["reset_pending"])
        bad = _init_state["bad"]
        calls = [dict(c) for c in _init_state["calls"]]
        events = [dict(e) for e in _init_state.get("events", ())]
    else:
        meta, model = {}, ""
        calls, head = [], []
        nblocks = 0
        has_fresh = [False]   # 已出现逐次 token_usage_record → token_count 累积量会被整体丢弃
        pending = []
        markers = []
        # 加密思考字节级统计：[enc_count, enc_bytes, summary_count, reasoning_output_tokens]
        enc_stats = [0, 0, 0, 0]
        reset_pending = False
        bad = 0
        events = []
    matched_reply = None
    matched_messages = {}
    ctx = []
    response = []
    want_turns = turn_index or (keep_ctx and not lean)
    want_reason_out = keep_ctx and not lean and not turn_index and keep_outputs
    # lean 详情：纯字符串工具返回走字节级快路径（仅需长度/估算/bloom 文本）。
    fast_out = keep_ctx and lean and not turn_index
    reason_out = []
    is_reasoning = [False]
    is_output = [False]
    messages = {}
    # 检查点里的 calls/events 条目冻结成不可变副本，多个检查点共享同一批 dict。
    # 行边界时此前的记录已处理完毕，之后不会再被修改。
    frozen_calls, frozen_events, frozen_n = [], [], [0, 0]
    next_mark = [(_start_offset + _ckpt_every) if (_ckpt_out is not None and _ckpt_every > 0)
                 else float("inf")]

    def _state_now():
        while frozen_n[0] < len(calls):
            frozen_calls.append(dict(calls[frozen_n[0]]))
            frozen_n[0] += 1
        while frozen_n[1] < len(events):
            frozen_events.append(dict(events[frozen_n[1]]))
            frozen_n[1] += 1
        keep_calls = ([c for c in frozen_calls if "_legacy" not in c]
                      if has_fresh[0] else list(frozen_calls))
        state = {
            "meta": dict(meta),
            "model": model,
            "head": [dict(h) for h in head],
            "nblocks": nblocks,
            "has_fresh": has_fresh[0],
            "pending": list(pending),
            "markers": [dict(m) for m in markers],
            "enc_stats": list(enc_stats),
            "reset_pending": reset_pending,
            "bad": bad,
            "calls": keep_calls,
        }
        if frozen_events:
            state["events"] = list(frozen_events)
        return state

    def _snapshot_state(complete_off):
        if _ckpt_out is None or "offset" in _ckpt_out:
            return
        _ckpt_out["offset"] = complete_off
        _ckpt_out["state"] = _state_now()

    def _mark_state(complete_off):
        next_mark[0] = complete_off + _ckpt_every
        if "offset" not in _ckpt_out:
            _ckpt_out.setdefault("marks", []).append((complete_off, _state_now()))

    def _handle_compacted_head(hb):
        nonlocal reset_pending
        p_pl = hb.find(b'"payload"')
        if p_pl <= 0:
            return False
        m_ts = _FAST_TS_RX.search(hb, 0, p_pl)
        if not m_ts or hb.count(b"{", 0, m_ts.start()) != 1:
            return False
        raw_ts = m_ts.group(1)
        if raw_ts is not None:
            try:
                ts_val = _ms(raw_ts.decode("ascii"))
            except (UnicodeDecodeError, ValueError):
                return False
        else:
            num_b = m_ts.group(2)
            ts_val = _ms(float(num_b) if b"." in num_b else int(num_b))
        markers.append({"at": nblocks, "ts": ts_val,
                        "kind": "compacted", "marker_only": True})
        pending.clear()
        response.clear()
        reason_out.clear()
        reset_pending = True
        return True

    def _try_skip_head(hb, buf=None, pos=0, end=0, is_long=False):
        nonlocal nblocks, model
        top_t, pt, after = _record_types(hb)
        if top_t is None:
            return False
        if top_t not in _USED_TOP_TYPES:
            return True
        if top_t == b"event_msg":
            if want_turns and (pt is None or pt in _TURN_BYTES):
                return False
            if has_fresh[0]:
                return True
            if pt is not None:
                return pt != b"token_count"
            # 老格式的 payload.type 可能在嵌套对象之后，须核对整行。
            if not is_long or buf is None:
                return b'"token_count"' not in hb
            return buf.find(b'"token_count"', pos, end) < 0
        if top_t != b"response_item":
            if top_t == b"compacted":
                return _handle_compacted_head(hb)
            if top_t == b"turn_context":
                raw_tc = buf[pos:end] if (is_long and buf is not None) else hb
                cnt_m = raw_tc.count(b'"model"')
                if cnt_m == 0:
                    return True
                if cnt_m == 1:
                    mm = _FAST_MODEL_RX.search(raw_tc)
                    if mm is not None:
                        val = mm.group(1).decode("utf-8", "replace")
                        if val:
                            model = val
                        return True
            return False
        if pt is None:
            return False
        if pt not in _RESPONSE_BLOCK_TYPES:
            if pt == b"reasoning" and want_reason_out:
                is_reasoning[0] = True
                return False
            return not ((keep_ctx or turn_index) and pt == b"compaction")
        if fast_out and (pt == b"function_call_output" or pt == b"custom_tool_call_output"):
            is_output[0] = True
            return False
        if keep_ctx or (turn_index and pt == b"message"):
            return False
        if pt == b"message":
            if len(head) < 8:
                role = _FAST_ROLE_RX.search(hb, after)
                if not role or role[1] == b"user":
                    return False
        elif pt in (b"function_call", b"custom_tool_call"):
            src_h = hb
            name = _FAST_NAME_RX.search(src_h, after)
            if not name and is_long and buf is not None:
                # encrypted_content 常把 name 推到 512 B 之外（实测 p95≈796 B），放宽到 4 KB 再搜一次。
                lim4k = pos + 4096 if end - pos > 4096 else end
                src_h = buf[pos:lim4k]
                name = _FAST_NAME_RX.search(src_h, after)
            if (not name or src_h.find(b"{", after, name.start()) >= 0
                    or src_h.find(b'"arguments"', after, name.start()) >= 0
                    or src_h.find(b'"input"', after, name.start()) >= 0):
                return False
            pending.append(name[1].decode("utf-8", "replace"))
        nblocks += 1
        return True

    def _filter_reasoning_raw(raw_b, hb):
        """对 reasoning 行做字节级加密统计与空摘要快跳；返回 None 表示无需 JSON 解码。"""
        sp = hb.find(b'"summary":[]')
        if sp > 0 and hb[sp - 1] in (44, 123):
            empty_sum = True
            search_from = sp + 12
        else:
            empty_sum = _is_empty_reasoning_summary(hb)
            search_from = 0
            if not empty_sum:
                bounds = _reasoning_summary_bounds(raw_b)
                if bounds is not None:
                    search_from = bounds[1]
        ep = raw_b.find(b'"encrypted_content":"', search_from)
        if ep > 0 and raw_b[ep - 1] in (44, 123):
            vs = ep + 21
            ve = raw_b.find(b'"', vs)
            if ve >= vs and raw_b.find(b"\\", vs, ve) < 0:
                enc_span = (vs, ve)
            else:
                enc_span = _json_str_value_span(raw_b, b'"encrypted_content"', start=search_from)
        else:
            enc_span = _json_str_value_span(raw_b, b'"encrypted_content"', start=search_from)
        if enc_span is not None and enc_span[1] > enc_span[0]:
            enc_stats[0] += 1
            enc_stats[1] += enc_span[1] - enc_span[0]
        if empty_sum:
            return None
        if enc_span is not None and enc_span[1] > enc_span[0]:
            return raw_b[:enc_span[0]] + raw_b[enc_span[1]:]
        return raw_b

    def _iter_records():
        jdec = _JDEC

        def _scan_buf(buf, base_off, size):
            pos = 0
            while pos < size:
                if base_off + pos >= next_mark[0]:
                    _mark_state(base_off + pos)
                nl = buf.find(b"\n", pos)
                if nl < 0:
                    _snapshot_state(base_off + pos)
                    end = size
                else:
                    end = nl
                if end == pos or (buf[pos] in (13, 32, 9) and not buf[pos:end].strip()):
                    pos = end + 1
                    continue
                e = end
                while e > pos and buf[e - 1] in (13, 32, 9):
                    e -= 1
                if e > pos and buf[e - 1] == 125:
                    is_long = end - pos > 512
                    hb = buf[pos:pos + 512] if is_long else buf[pos:end]
                    if _try_skip_head(hb, buf, pos, end, is_long):
                        pos = end + 1
                        continue
                raw_b = buf[pos:end]
                if is_reasoning[0]:
                    is_reasoning[0] = False
                    raw_b = _filter_reasoning_raw(raw_b, hb)
                    if raw_b is None:
                        pos = end + 1
                        continue
                raw_b = strip_image_payloads(raw_b)
                if is_output[0]:
                    is_output[0] = False
                    row = _fast_output_row(raw_b, bloom is not None, tokens)
                    if row is not None:
                        yield row
                        pos = end + 1
                        continue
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
            _snapshot_state(base_off + size)

        if not path.endswith(".zst"):
            if _start_offset > 0:
                with open(path, "rb") as fh:
                    fh.seek(_start_offset)
                    tail_buf = fh.read()
                yield from _scan_buf(tail_buf, _start_offset, len(tail_buf))
                return
            import mmap as _mmap
            with open(path, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                if not size:
                    _snapshot_state(0)
                    return
                try:
                    mm = _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ)
                except (OSError, ValueError):
                    mm = None
                if mm is not None:
                    try:
                        yield from _scan_buf(mm, 0, size)
                    finally:
                        mm.close()
                    return
        for raw in _raw_lines(path):
            if raw.endswith((b"}\n", b"}\r\n", b"}")):
                is_long = len(raw) > 512
                hb = raw[:512] if is_long else raw
                if _try_skip_head(hb, raw, 0, len(raw), is_long):
                    continue
            if is_reasoning[0]:
                is_reasoning[0] = False
                raw = _filter_reasoning_raw(raw, hb)
                if raw is None:
                    continue
            raw = strip_image_payloads(raw)
            if is_output[0]:
                is_output[0] = False
                row = _fast_output_row(raw, bloom is not None, tokens)
                if row is not None:
                    yield row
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
            if meta:
                # 子线程 rollout 重放父线程历史时可能夹带父线程的第二条 session_meta（thread_source=user）；
                # 文件身份只认首条 session_meta（与 turn_index 首条即 break 一致），不被重放头覆盖。
                continue
            source = pl.get("source")
            sub = source.get("subagent") if isinstance(source, dict) else None
            spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
            parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
            root_sid = pl.get("session_id") or pl.get("id") or ""
            tid = pl.get("id") if isinstance(pl.get("id"), str) else ""
            sub_kind = _sub_thread_kind(pl)
            p_raw = pl.get("parent_thread_id") if isinstance(pl.get("parent_thread_id"), str) else ""
            parent_root = (parent if isinstance(parent, str) and parent else (p_raw or root_sid)) if sub_kind else ""
            meta = {"sid": root_sid, "cwd": pl.get("cwd") or "",
                    "parent": parent if isinstance(parent, str) else "",
                    "tid": tid,
                    "is_sub_thread": bool(sub_kind),
                    "sub_kind": sub_kind,
                    "parent_root": parent_root,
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
            reason_out.clear()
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
            rt = u.get("reasoning_output_tokens")
            if isinstance(rt, int) and not isinstance(rt, bool) and rt > 0:
                enc_stats[3] += rt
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
            if want_reason_out and reason_out:
                calls[-1]["_reason_out"] = reason_out[:]
                reason_out.clear()
            continue

        if t == "response_item":
            if pt == "reasoning":
                # 只读可见 summary（本地拿不到加密思考原文）；密文不进入 ctx、缓存与索引。
                if want_reason_out:
                    s_txt = _reasoning_summary_text(pl)
                    if s_txt:
                        enc_stats[2] += 1
                        reason_out.append(s_txt)
                continue
            if pt == "compaction":
                # 实测后续 input_tokens 未收缩（ratio≈1.03–1.18），只记位置标记，不置 reset_pending。
                markers.append({"at": nblocks, "ts": _ms(d.get("timestamp")),
                                "kind": "compaction", "marker_only": True})
                continue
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
                    if message_keys:
                        key = (k, item["at"], item["digest"])
                        if key in message_keys:
                            matched_messages[key] = txt
                    events.append(item)
                continue
            if pt in ("function_call", "custom_tool_call"):
                pending.append(pl.get("name") or "?")
            if not keep_ctx:
                if k == "user" and len(head) < 8:
                    txt = _text(pl)
                    if not _is_injected_user(txt):
                        head.append({"k": "user", "t": txt})
                continue
            if k:
                fo = d.get("_fo") if fast_out else None
                if fo is not None:
                    # 与下方 lean 字符串路径逐字段一致：bloom 文本、长度、估算、工具名、call_id、退出码。
                    n_txt, e_txt, f_txt = fo
                    if bloom is not None:
                        bloom.add(f_txt)
                    tool = pl.get("name") or ""
                    ctx.append({"k": k, "l": "工具返回 · %s" % tool, "n": n_txt, "t": "",
                                "c": "", "ts": _ms(d.get("timestamp")),
                                "e": e_txt if tokens else 0, "src": "codex"})
                    ctx[-1].update(tool=tool, cid=pl.get("call_id"), exit_code=exit_code(pl))
                    continue
                txt = _text(pl) if pt in ("message", "agent_message") else (
                    pl.get("arguments") or pl.get("input") or "")
                if pt in ("function_call_output", "custom_tool_call_output"):
                    txt = pl.get("output") or ""
                lean_metrics = None
                if not isinstance(txt, str):
                    if lean and k == "tool_result":
                        lean_metrics = _lean_output_metrics(txt, bloom)
                    if lean_metrics is None:
                        txt = json.dumps(txt, ensure_ascii=False)
                if lean_metrics is not None:
                    n_txt, e_txt = lean_metrics
                    ctx.append({"k": k, "l": "工具返回 · %s" % (pl.get("name") or ""), "n": n_txt, "t": "",
                                "c": "", "ts": _ms(d.get("timestamp")),
                                "e": e_txt if tokens else 0, "src": "codex",
                                "tool": pl.get("name") or "", "cid": pl.get("call_id"),
                                "exit_code": exit_code(pl)})
                    continue
                if k == "user" and _is_injected_user(txt):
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
                if k == "user" and len(head) < 8 and not _is_injected_user(txt):
                    head.append({"k": "user", "t": txt})
                if bloom is not None:
                    bloom.add(txt)
                ctx.append({"k": k, "l": kind_label[0], "n": len(txt), "t": "" if lean else txt,
                            "c": "", "ts": _ms(d.get("timestamp")),
                            "e": _est(txt) if tokens else 0, "src": "codex"})
                if k in ("tool_call", "tool_result"):
                    tool = pl.get("name") or ""
                    ctx[-1].update(tool=tool, cid=pl.get("call_id"),
                                   exit_code=exit_code(pl) if k == "tool_result" else None)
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
    if enc_stats[0]:
        meta["_enc_reasoning_count"] = enc_stats[0]
        meta["_enc_reasoning_bytes"] = enc_stats[1]
    if enc_stats[2]:
        meta["_reasoning_summary_count"] = enc_stats[2]
    if enc_stats[3]:
        meta["_reasoning_tokens"] = enc_stats[3]
    for c in calls:
        for idx in c.pop("_response", ()):
            b = ctx[idx]
            b["seq"] = c["seq"]
            if b["k"] == "assistant" and not lean and keep_outputs:
                c.setdefault("out", []).append({"kind": "assistant", "label": "助手回复",
                                                "text": b["t"], "idx": idx})
        ro = c.pop("_reason_out", None)
        if ro:
            # 可见思考摘要不占 ctx 块号（模型后续不重发其明文），作为调用输出段展示与检索；
            # 不设 idx，scope=all / outputs 搜索能像 WorkBuddy reasoning 段一样检索到它。
            out_list = c.setdefault("out", [])
            c["out"] = [{"kind": "reasoning", "label": "思考摘要", "text": t} for t in ro] + out_list

    sid = meta.get("sid") or os.path.basename(path).replace("rollout-", "").split(".")[0]
    cwd = meta.get("cwd") or ""
    title = _title(head if (not keep_ctx or lean) else ctx, cwd)
    result = {"meta": meta, "model": model, "ctx": ctx, "calls": calls,
              "sid": sid, "cwd": cwd, "title": title, "bad": bad}
    if turn_index and reply_key is not None:
        result["reply"] = matched_reply
    if turn_index and message_keys:
        result["messages"] = matched_messages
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
# 纯 .jsonl 行边界检查点：path -> ((dev, ino), offset, prefix_len, prefix_sha256, state, marks, fsig)
#   offset/state  文件末（或末尾残行起点）的解析状态；文件仅尾部追加时 seek(offset) 只解新增字节，
#                 截断/inode 变动/文件头变更自动回退全量解析。
#   marks         文件中段按字节间隔记录的 ((offset, state), ...)，供同源分片借用较短的公共前缀。
#   fsig          解析期间文件未变时的 (dev, ino, size, mtime_ns, ctime_ns)；None 表示本条只能
#                 用于同路径尾部续解，不能借给其他分片（同路径续解只核验文件头，不算逐字节核验）。
# 跨分片借用（_borrow_prefix）：同模式、同 4 KB 文件头、来源文件签名未变，且来源与目标的
# [0:offset) 逐字节相等（mmap 分块比较）才复用来源的状态，只解析目标的 [offset:)。
# 浅解析（keep_ctx=False）与守候轮次索引（turn_index=True）各用一张表，绝不混用。
_TAIL_CKPT = collections.OrderedDict()
_TURN_CKPT = collections.OrderedDict()
_TAIL_CKPT_MAX = 32
_TAIL_CKPT_MRU_KEEP = 8
_TAIL_CKPT_MIN_BYTES = 256 * 1024
_TAIL_HEAD_BYTES = 4096
_TAIL_LOCK = threading.Lock()
_PREFIX_MARKS = 4
_PREFIX_MARK_MIN = 1 << 20
_PREFIX_CMP_CHUNK = 1 << 20
_PREFIX_CANDIDATES = 4
# 仅供观测/测试：borrow=跨分片借用次数，borrow_bytes=借用跳过的字节，tail=同路径续解，reject=核验未过
_PREFIX_STATS = {"borrow": 0, "borrow_bytes": 0, "tail": 0, "reject": 0}


def _evict_tail_ckpt_locked(store=None):
    """按大小优先淘汰检查点，同时保留最近访问的 _TAIL_CKPT_MRU_KEEP 个活跃文件。"""
    store = _TAIL_CKPT if store is None else store
    keys = list(store.keys())
    candidates = keys[:-_TAIL_CKPT_MRU_KEEP] if _TAIL_CKPT_MRU_KEEP > 0 else keys
    if not candidates:
        candidates = keys
    victim = min(candidates, key=lambda k: store[k][1])
    store.pop(victim, None)


def _file_prefix_hash(fh, nbytes):
    fh.seek(0)
    return hashlib.sha256(fh.read(nbytes)).hexdigest()


def _ckpt_sig(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _common_prefix_len(ma, mb, limit):
    """ma/mb 在 [0:limit) 内的逐字节公共前缀长度（分块比较，首个不等块内二分定位）。"""
    pos = 0
    step = _PREFIX_CMP_CHUNK
    while pos < limit:
        end = min(pos + step, limit)
        a = ma[pos:end]
        b = mb[pos:end]
        if a != b:
            lo, hi = 0, min(len(a), len(b))
            if a[:hi] == b[:hi]:
                return pos + hi
            # 不变式：a[:lo] == b[:lo]，a[:hi] != b[:hi]
            while hi - lo > 1:
                mid = (lo + hi) // 2
                if a[lo:mid] == b[lo:mid]:
                    lo = mid
                else:
                    hi = mid
            return pos + lo
        pos = end
    return limit


def _thin_marks(marks, end_off, limit):
    """保留至多 limit 个中段检查点：反复去掉左右邻距最小的一个，使剩余点尽量均匀。"""
    uniq = sorted({o: s for o, s in marks if 0 < o < end_off}.items())
    while len(uniq) > limit:
        best_i, best_gap = 0, None
        for i in range(len(uniq)):
            lo = uniq[i - 1][0] if i else 0
            hi = uniq[i + 1][0] if i + 1 < len(uniq) else end_off
            if best_gap is None or hi - lo < best_gap:
                best_i, best_gap = i, hi - lo
        uniq.pop(best_i)
    return tuple(uniq)


def _borrow_prefix(p, st, store, mm_b):
    """在同模式检查点表里找与 p 逐字节共享前缀的其他分片，返回 (offset, state, 可继承中段点)。"""
    import mmap as _mmap
    size = st.st_size
    dev_ino = (st.st_dev, st.st_ino)
    with _TAIL_LOCK:
        cands = []
        for k, v in store.items():
            if k == p or v[6] is None or v[0] == dev_ino:
                continue
            top = max([o for o in [v[1]] + [m[0] for m in v[5]] if 0 < o <= size] or [0])
            if top:
                cands.append((top, k, v))
    if not cands:
        return 0, None, ()
    cands.sort(key=lambda x: -x[0])
    heads = {}
    best_off, best_state, best_marks = 0, None, ()
    for top, k, v in cands[:_PREFIX_CANDIDATES]:
        if top <= best_off:
            break
        plen = v[2]
        if plen > size:
            continue
        h = heads.get(plen)
        if h is None:
            h = heads[plen] = hashlib.sha256(mm_b[:plen]).hexdigest()
        if h != v[3]:
            continue
        try:
            if _ckpt_sig(os.stat(k)) != v[6]:
                continue
            with open(k, "rb") as fa:
                with _mmap.mmap(fa.fileno(), 0, access=_mmap.ACCESS_READ) as ma:
                    eq = _common_prefix_len(ma, mm_b, top)
                # 比较期间来源被改写则作废（ctime 不可伪造回退）。
                if _ckpt_sig(os.fstat(fa.fileno())) != v[6]:
                    continue
        except (OSError, ValueError):
            continue
        ok = [(o, s) for o, s in ((v[1], v[4]),) + tuple(v[5]) if 0 < o <= eq]
        if not ok:
            with _TAIL_LOCK:
                _PREFIX_STATS["reject"] += 1
            continue
        o, s = max(ok, key=lambda x: x[0])
        if o > best_off:
            best_off, best_state = o, s
            best_marks = tuple(m for m in v[5] if m[0] < o)
    return best_off, best_state, best_marks


def _mode_parse(p, mode, **kw):
    if mode == "turn":
        return parse(p, turn_index=True, **kw)
    return parse(p, keep_ctx=False, **kw)


def _parse_shared(p, st, mode="light", cache=True):
    """浅解析 / 轮次索引的检查点入口：同路径尾部续解 → 跨分片前缀借用 → 全量解析。

    cache=False（隐私会话）时不写入并清掉该路径旧检查点，仍可借用其他分片的已缓存前缀。
    """
    store = _TURN_CKPT if mode == "turn" else _TAIL_CKPT
    if not p.endswith(".jsonl") or st.st_size < _TAIL_CKPT_MIN_BYTES:
        if not cache:
            with _TAIL_LOCK:
                store.pop(p, None)
        return _mode_parse(p, mode)
    dev_ino = (st.st_dev, st.st_ino)
    with _TAIL_LOCK:
        ck = store.get(p)
        if ck is not None:
            if cache:
                store.move_to_end(p)
            else:
                store.pop(p, None)
    start_off = 0
    init_state = None
    keep_marks = ()
    trusted = True
    if ck is not None and ck[0] == dev_ino and st.st_size > ck[1]:
        ck_off, ck_plen, ck_phash, ck_state = ck[1], ck[2], ck[3], ck[4]
        try:
            with open(p, "rb") as fh:
                if _file_prefix_hash(fh, ck_plen) == ck_phash:
                    start_off = ck_off
                    init_state = ck_state
                    trusted = False
                    with _TAIL_LOCK:
                        _PREFIX_STATS["tail"] += 1
        except OSError:
            pass
    if init_state is None:
        import mmap as _mmap
        try:
            with open(p, "rb") as fh:
                with _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ) as mm_b:
                    b_off, b_state, b_marks = _borrow_prefix(p, st, store, mm_b)
        except (OSError, ValueError):
            b_off, b_state, b_marks = 0, None, ()
        if b_state is not None:
            start_off, init_state = b_off, b_state
            keep_marks = b_marks + ((b_off, b_state),)
            with _TAIL_LOCK:
                _PREFIX_STATS["borrow"] += 1
                _PREFIX_STATS["borrow_bytes"] += b_off
    new_ck = {}
    every = max(_PREFIX_MARK_MIN, st.st_size // (_PREFIX_MARKS + 1)) if (cache and trusted) else 0
    r = _mode_parse(p, mode, _start_offset=start_off, _init_state=init_state,
                    _ckpt_out=new_ck, _ckpt_every=every)
    if not cache:
        return r
    off = new_ck.get("offset")
    if off and off >= _TAIL_CKPT_MIN_BYTES and "state" in new_ck:
        try:
            plen = min(_TAIL_HEAD_BYTES, off)
            with open(p, "rb") as fh:
                phash = _file_prefix_hash(fh, plen)
                st2 = os.fstat(fh.fileno())
            fsig = None
            marks = ()
            if trusted and _ckpt_sig(st2) == _ckpt_sig(st):
                fsig = _ckpt_sig(st2)
                marks = _thin_marks(keep_marks + tuple(new_ck.get("marks", ())), off, _PREFIX_MARKS)
            with _TAIL_LOCK:
                store[p] = (dev_ino, off, plen, phash, new_ck["state"], marks, fsig)
                store.move_to_end(p)
                while len(store) > _TAIL_CKPT_MAX:
                    _evict_tail_ckpt_locked(store)
        except OSError:
            pass
    return r


def _parse_with_tail_ckpt(p, st):
    return _parse_shared(p, st, "light")


def parse_turns(path, cache=True):
    """turn_index=True 的检查点入口（codex_parts 冷索引多分片时跳过重放的父分片前缀）。

    只用于不取正文的轮次索引；带 reply_key / message_keys 的取文调用仍直接走 parse()。
    """
    try:
        st = os.stat(path)
    except OSError:
        return parse(path, turn_index=True)
    return _parse_shared(path, st, "turn", cache=cache)


def drop_turn_ckpt(path):
    """移除指定路径的轮次索引检查点（隐私开启等场景）。"""
    with _TAIL_LOCK:
        _TURN_CKPT.pop(path, None)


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
    r = _parse_with_tail_ckpt(p, st)
    _PARSED[p] = (key, r)
    # 超过阈值时按当前存活文件数动态抬高下次清理水位，避免真实 rollout > 4096 时
    # 每次未命中都重走全盘 session_files() 退化成 O(N^2)。
    if len(_PARSED) > _PARSED_PRUNE_AT:
        live = set(session_files())
        for k in [k for k in _PARSED if k not in live]:
            _PARSED.pop(k, None)
        with _TAIL_LOCK:
            for k in [k for k in _TAIL_CKPT if k not in live]:
                _TAIL_CKPT.pop(k, None)
            for k in [k for k in _TURN_CKPT if k not in live]:
                _TURN_CKPT.pop(k, None)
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
    try:
        st = os.stat(path)
    except OSError:
        return path, parse(path, keep_ctx=False)
    return path, _parse_with_tail_ckpt(path, st)


def _build_codex_summary(sid_id, pool, files_count, mtime, *, is_sub=0, root="", agent="codex",
                          agent_reqs=None, fallback_ws="", title_override=None):
    best_p, best_mt, best_r = pool[0]
    for p, mt, r_cand in pool[1:]:
        if (len(r_cand["calls"]), mt) > (len(best_r["calls"]), best_mt):
            best_p, best_mt, best_r = p, mt, r_cand
    r = best_r
    cs = _merge_calls([item[2]["calls"] for item in pool])
    billed = [c for c in cs if c["pin"]]
    pin = sum(c["pin"] for c in billed)
    hit = sum(c["hit"] for c in billed)
    pout = sum(c["pout"] for c in billed)
    models, days, day_models, daily = {}, {}, {}, {}
    turns = set()
    cost_fresh = cost_cache = cost_out = 0.0
    unpriced = 0
    is_skipped_sub = (agent == "codex-guardian" or (
            agent == "codex-subagent" and os.environ.get("_TT_SKIP_SUBAGENTS") == "1"))
    _cost_split = None
    _cost_parts = None
    if is_skipped_sub:
        try:
            import pricing as _pricing
            _cost_split = _pricing.cost_split
            _cost_parts = _pricing.cost_parts_cny
        except ImportError:
            _cost_split = None
            _cost_parts = None
    for c in billed:      # days 与 calls/pin 同口径
        m = c["model"]
        if m and c["pin"]:
            models[m] = models.get(m, 0) + c["pin"]
        add_day_usage(days, day_models, daily, _day(c["ts"]), m, c["pin"], c["hit"], c["pout"])
        if _cost_split is not None:
            parts = _cost_split(m, c["pin"], c["hit"], c["pout"], c["ts"])
            if parts is None:
                unpriced += 1
            else:
                cost_fresh += parts[0]
                cost_cache += parts[1]
                cost_out += parts[2]
        if c["turn"]:
            turns.add(c["turn"])
    title = title_override if title_override is not None else r["title"]
    summ = {
        "path": "codex://" + sid_id, "id": "codex-" + sid_id,
        "ai": title, "turns": len(turns), "calls": len(billed),
        "credit": 0, "pin": pin, "pout": pout, "hit": hit,
        "miss": pin - hit, "rate": (hit / pin) if pin else 0,
        "models": models, "votes": {k: {k: v} for k, v in models.items()},
        "days": days, "day_models": day_models, "_day_usage": daily, "agent": agent,
        "is_sub": int(bool(is_sub)), "root": root,
        "first_ts": cs[0]["ts"] if cs else 0,
        "agent_calls": [], "agent_reqs": list(agent_reqs) if agent_reqs is not None else [sid_id],
        "skipped": r["bad"], "meta_ok": True,
        "ws": r["cwd"] or fallback_ws or "(未知工作区)", "src": "codex",
        "raw_calls": len(cs), "file": best_p,
        "mtime": mtime, "parts": files_count,
    }
    if _cost_split is not None:
        summ["_light_cost"] = (cost_fresh, cost_cache, cost_out, unpriced)
    if is_skipped_sub and not os.environ.get("TRACE_NO_ROWS"):
        # 跳过 deep 扫描的 guardian / subagent 已有轻量调用列表 cs：顺手生成紧凑 CallRows
        # 供 /api/analytics/aggregate、/api/analytics/calls、/tools、/rank?what=call 直接复用，
        # 避免回退 STORE.get 同步重解析上百个审查会话。
        try:
            from array import array
            import sys as _sys
            from gen_trace import CallRows
            _intern = _sys.intern
            cseq, cturn = array("I"), array("I")
            cpin, chit, cpout, cts = array("q"), array("q"), array("q"), array("q")
            ccr, ccost = array("d"), array("d")
            cmod, ctool = [], []
            for ci, c in enumerate(cs, 1):
                pin_v = int(c["pin"] or 0)
                hit_v = int(c["hit"] or 0)
                pout_v = int(c["pout"] or 0)
                ts_v = int(c.get("ts") or 0)
                m_v = c.get("model") or ""
                tl_v = c.get("tool") or ""
                tn_raw = c.get("turn") or 0
                tn_v = tn_raw if type(tn_raw) is int and tn_raw > 0 else 0
                cseq.append(ci)
                cpin.append(pin_v)
                chit.append(hit_v)
                cpout.append(pout_v)
                cts.append(ts_v)
                cmod.append(_intern(m_v) if m_v else "")
                ctool.append(_intern(tl_v) if tl_v else "")
                ccr.append(0.0)
                if _cost_parts is not None:
                    p_c = _cost_parts(m_v, pin_v, hit_v, pout_v, ts_v)
                    ccost.append(p_c[3] if p_c is not None else 0.0)
                else:
                    ccost.append(0.0)
                cturn.append(tn_v)
            summ["rows_c"] = CallRows(
                cseq, cpin, chit, cpout, cts, tuple(cmod), tuple(ctool), ccr, cturn, ccost)
        except Exception:
            pass
    return summ


def merge_parsed(items, mtime_map=None):
    """把 [(path, parse 结果)] 按根 session_id 汇总成会话摘要（scan 的纯后半段）。

    主会话保留根 session_id 与全部物理分片数 parts（供 codex_parts / tt wait 核验），
    但自身 calls / pin / turns / ctx 主文件只从主线程分片合并。
    当组内存在主线程时，Guardian / thread_spawn 等子线程按各自线程 ID（meta.tid）
    独立输出为 is_sub=1、root=父线程 ID 的子会话摘要，避免 18% 总输入与近半未命中
    token 从 /stats 和费用账本中蒸发；整组无主线程时回退为单条兜底汇总。
    """
    groups = collections.OrderedDict()
    for p, r in items:
        if mtime_map is not None and p in mtime_map:
            mt = mtime_map[p]
        else:
            try:
                mt = os.path.getmtime(p)
            except OSError:
                mt = 0
        rm = r.get("meta") or {}
        is_main = not rm.get("is_sub_thread") and not rm.get("parent")
        g = groups.get(r["sid"])
        if g is None:
            g = groups[r["sid"]] = {"all": [], "main": [], "subs": [], "mtime": mt, "files": 0}
        g["all"].append((p, mt, r))
        g["files"] += 1
        g["mtime"] = max(g["mtime"], mt)
        if is_main:
            g["main"].append((p, mt, r))
        else:
            g["subs"].append((p, mt, r))

    out = []
    for sid, g in groups.items():
        if g["main"]:
            main_summ = _build_codex_summary(
                sid, g["main"], g["files"], g["mtime"],
                is_sub=0, root="", agent="codex", agent_reqs=[sid],
            )
            out.append(main_summ)
            main_ws = main_summ["ws"]
            sub_groups = collections.OrderedDict()
            for p, mt, r_sub in g["subs"]:
                rm = r_sub.get("meta") or {}
                tid = rm.get("tid") or os.path.basename(p).replace("rollout-", "").split(".")[0]
                if not tid or tid == sid:
                    continue
                sg = sub_groups.get(tid)
                if sg is None:
                    sg = sub_groups[tid] = {"pool": [], "mtime": mt, "sub_kind": rm.get("sub_kind") or "subagent",
                                            "parent_root": rm.get("parent_root") or rm.get("parent") or sid}
                sg["pool"].append((p, mt, r_sub))
                sg["mtime"] = max(sg["mtime"], mt)
            for tid, sg in sorted(sub_groups.items(), key=lambda kv: -kv[1]["mtime"]):
                sk = sg["sub_kind"]
                agent = "codex-guardian" if sk == "guardian" else "codex-subagent"
                proot = sg["parent_root"]
                if proot == tid:
                    proot = sid
                title_ovr = None
                if sk == "guardian":
                    cand_t = sg["pool"][0][2]["title"]
                    if not cand_t or cand_t in ("(无标题)", os.path.basename(sg["pool"][0][2]["cwd"] or "")):
                        title_ovr = "Guardian 自动审查"
                out.append(_build_codex_summary(
                    tid, sg["pool"], len(sg["pool"]), sg["mtime"],
                    is_sub=1, root=proot, agent=agent, agent_reqs=[tid],
                    fallback_ws=main_ws, title_override=title_ovr,
                ))
        else:
            best_r = g["all"][0][2]
            out.append(_build_codex_summary(
                sid, g["all"], g["files"], g["mtime"],
                is_sub=int(bool(best_r["meta"].get("parent"))),
                root=best_r["meta"].get("parent") or "",
                agent="codex", agent_reqs=[sid],
            ))
    return out


def build(path, file_hint=None, tokens=True, lean=False, bloom=None, keep_outputs=True):
    """伪路径 codex://<sid> → (ctx, calls, meta, turns)。

    同一 sid 的多个分片里取 calls 最多的那份：块级详情必须与 calls 同源，
    把不同分片的块拼在一起会让 ctxN 错位。会话级统计走 scan() 的合并口径。
    """
    sid = path.split("://", 1)[1]
    def _file_mtime(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0

    def _is_sub(r):
        rm = r.get("meta") or {}
        return bool(rm.get("is_sub_thread") or rm.get("parent"))

    def _is_exact_sub_tid(r):
        return _is_sub(r) and (r.get("meta") or {}).get("tid") == sid

    def _matches_target(r):
        return r["sid"] == sid or _is_exact_sub_tid(r)

    best = None
    sub_fallback = None
    seen = set()
    # 调用方已知最完整分片路径时直接解析，避免枚举全部 rollout 并避免文件名 uuid
    # 不匹配时退回全库扫描；查根 sid 时若 file_hint 指向子线程，保留兜底并继续寻找主线程分片；
    # 查独立子会话 codex://<tid> 时直接命中该子线程文件。
    if file_hint and os.path.isfile(file_hint):
        seen.add(file_hint)
        try:
            r = parse(file_hint, tokens=tokens, lean=lean, bloom=bloom, keep_outputs=keep_outputs)
            if _is_exact_sub_tid(r):
                best = r
            elif r["sid"] == sid:
                if _is_sub(r):
                    sub_fallback = r
                else:
                    best = r
        except Exception:
            pass
    if best is None:
        files = session_files()
        # 文件名里带 sid 的前 8 位（uuid 足够唯一），先缩小到 1–3 个文件再解析，
        # 否则每次打开会话都要把上百个 rollout 全解一遍。
        cand = [p for p in files if p not in seen and sid[:8] in os.path.basename(p)]
        if len(cand) > 1 and (lean or bloom is not None):
            ranked = []
            for p in cand:
                seen.add(p)
                try:
                    r = _parse_cached(p)
                except Exception:
                    continue
                if r is not None and _matches_target(r):
                    prio = 0 if _is_exact_sub_tid(r) else (1 if not _is_sub(r) else 2)
                    ranked.append((prio, -len(r["calls"]), -_file_mtime(p), p))
            ranked.sort()
            for _, _, _, best_p in ranked:
                try:
                    r = parse(best_p, tokens=tokens, lean=lean, bloom=bloom, keep_outputs=keep_outputs)
                    if _matches_target(r):
                        if _is_exact_sub_tid(r) or not _is_sub(r):
                            best = r
                            break
                        if sub_fallback is None:
                            sub_fallback = r
                except Exception:
                    continue
        else:
            best_rk = None
            for p in cand:
                seen.add(p)
                try:
                    r = parse(p, tokens=tokens, lean=lean, bloom=bloom, keep_outputs=keep_outputs)
                except Exception:
                    continue
                if _matches_target(r):
                    prio = 0 if _is_exact_sub_tid(r) else (1 if not _is_sub(r) else 2)
                    rk = (prio, -len(r["calls"]), -_file_mtime(p), p)
                    if best_rk is None or rk < best_rk:
                        best, best_rk = r, rk
            if best is not None and _is_sub(best) and not _is_exact_sub_tid(best):
                if sub_fallback is None:
                    sub_fallback = best
                best = None
    if best is None:
        ranked = []
        for p in files:
            if p in seen:
                continue
            seen.add(p)
            try:
                r = _parse_cached(p)
            except Exception:
                continue
            if r is not None and _matches_target(r):
                prio = 0 if _is_exact_sub_tid(r) else (1 if not _is_sub(r) else 2)
                ranked.append((prio, -len(r["calls"]), -_file_mtime(p), p))
        ranked.sort()
        for _, _, _, best_p in ranked:
            try:
                r = parse(best_p, tokens=tokens, lean=lean, bloom=bloom, keep_outputs=keep_outputs)
                if _matches_target(r):
                    best = r
                    break
            except Exception:
                continue
    if best is None:
        best = sub_fallback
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
        for key in ("_turn_events", "_turn_messages", "_turn_other_thread",
                    "_enc_reasoning_count", "_enc_reasoning_bytes",
                    "_reasoning_summary_count", "_reasoning_tokens"):
            if key in r["meta"]:
                meta[key] = r["meta"][key]
        return r["ctx"], cs, meta, turns
    raise KeyError("codex session not found: " + sid)


def _response_type(head):
    """空字节串表示不产块，None 表示格式不确定，须走 JSON 解码。"""
    match = _FAST_RECORD_RX.match(head)
    if match:
        if match[1] != b"response_item":
            return b""
        pt = match[2]
        if pt is not None:
            return pt if pt in _RESPONSE_BLOCK_TYPES else b""
    top, pt, _ = _record_types(head)
    if top is None:
        return None
    if top != b"response_item":
        return b""
    return pt if pt is None or pt in _RESPONSE_BLOCK_TYPES else b""


def _iter_block_lines(file_path, reverse, *, offsets=False):
    """先判定行首，mmap 上不复制确定不产块的长行。压缩文件只支持正向流。

    offsets=True 时每项为 (字节偏移, 行字节, pt_fast)，压缩文件偏移为 None；
    默认保持 (行字节, pt_fast) 不变。
    """
    if file_path.endswith((".zst", ".zstd")):
        if reverse:
            raise ValueError("compressed rollout cannot seek backwards")
        for raw in _zlines(file_path):
            pt = _response_type(raw[:512])
            if pt != b"" and raw and not raw.isspace():
                yield (None, raw, pt) if offsets else (raw, pt)
        return
    import mmap
    with open(file_path, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        if not size:
            return
        with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            cursor = size if reverse else 0
            while 0 <= cursor <= size:
                if reverse:
                    end = cursor
                    cursor = mm.rfind(b"\n", 0, end)
                    start = cursor + 1
                else:
                    start = cursor
                    nl = mm.find(b"\n", start)
                    end = nl if nl >= 0 else size
                    cursor = end + 1
                if end <= start:
                    continue
                head_end = start + 512
                if head_end > end:
                    head_end = end
                head = mm[start:head_end]
                pt = _response_type(head)
                if pt != b"":
                    raw = head if end - start <= 512 else mm[start:end]
                    yield (start, raw, pt) if offsets else (raw, pt)


_FOLD_CHUNK = 256 * 1024


def _line_may_match(raw, needles, fold, overlap):
    # 超长工具返回逐段折叠大小写，避免同时保留两份完整行。跨段匹配多看
    # 最长 needle 减一个字节，随后仍在原文中核对命中位置。
    if fold and len(raw) > _FOLD_CHUNK:
        single = needles[0] if len(needles) == 1 else None
        for start in range(0, len(raw), _FOLD_CHUNK):
            chunk = raw[start:start + _FOLD_CHUNK + overlap].lower()
            if (single in chunk) if single is not None else any(n in chunk for n in needles):
                return True
        return False
    hay = raw.lower() if fold else raw
    return needles[0] in hay if len(needles) == 1 else any(n in hay for n in needles)


def candidate_blocks(file_path, needles, fold, *, rows=None, reverse=False, need_ts=True):
    """按原始块号给出可能含检索词的块，调用方仍须在解码后的文本上精确匹配。

    倒序只用同一文件版本的列式块表定位尾部块号和工具标签。没有块表时正向
    记录 call_id，遇到无法还原的工具名由调用方回退完整解析。
    """
    if reverse and rows is None:
        raise ValueError("missing block count")
    index = len(rows) - 1 if reverse else 0
    step = -1 if reverse else 1
    call_names = {}
    untagged_call = False
    overlap = max(map(len, needles)) - 1
    # 列表或对象形式的工具返回会被 json.dumps 补空格，不能按原始分隔符排除。
    formatted = any(b": " in n or b", " in n for n in needles)
    for raw, pt_fast in _iter_block_lines(file_path, reverse):
        idx = index
        raw = strip_image_payloads(raw)
        possible = _line_may_match(raw, needles, fold, overlap)
        if not possible and b'"_tt_img"' in raw:
            # 占位文本（「图片」、尺寸/大小描述）在原始行字节中不存在，交给剥离后的精确匹配核对。
            possible = True
        # 多段消息在 _text 里直接拼接，匹配词可能跨段。
        if not possible and pt_fast in (b"message", b"agent_message"):
            possible = raw.count(b'"text"') >= 2 or b'"input_text":' in raw
        if not possible and (b'\\u' in raw or (formatted and _NONSTR_FIELD_RX.search(raw))):
            # 中英混写或大小写混合的 Unicode 转义，及列表/对象形式的工具字段，均须解码核对。
            possible = True
        if not possible and pt_fast and (raw.endswith((b"}", b"}\n", b"}\r\n"))
                                         or raw.rstrip(b" \t\r\n").endswith(b"}")):
            if rows is not None or pt_fast not in (b"function_call", b"custom_tool_call"):
                index += step
                continue
            head = raw[:512]
            cm, nm = _FAST_CID_RX.search(head), _FAST_NAME_RX.search(head)
            if len(raw) > 512 and (not cm or not nm):
                # encrypted_content 常把 name 推到 512 B 之外（实测 p95≈796 B），先搜前 4 KB 再搜尾部。
                wide = raw[:4096]
                cm = cm or _FAST_CID_RX.search(wide)
                nm = nm or _FAST_NAME_RX.search(wide)
                if not cm or not nm:
                    tail = raw[-512:]
                    cm = cm or _FAST_CID_RX.search(tail)
                    nm = nm or _FAST_NAME_RX.search(tail)
            if cm and nm:
                call_names[cm[1].decode("utf-8", "replace")] = nm[1].decode("utf-8", "replace")
                index += step
                continue
        try:
            d = json.loads(raw)
        except UnicodeDecodeError:
            try:
                d = json.loads(raw.decode("utf-8", "replace"))
            except (ValueError, RecursionError):
                continue
        except (ValueError, RecursionError):
            continue
        if not isinstance(d, dict) or d.get("type") != "response_item":
            continue
        pl = d.get("payload")
        if not isinstance(pl, dict):
            continue
        pt = pl.get("type")
        k = _BLOCK_KIND.get(pt)
        if pt == "message":
            role = pl.get("role") or "assistant"
            k = {"user": "user", "assistant": "assistant"}.get(role, "injected")
        if not k:
            continue
        index += step
        cid = pl.get("call_id")
        tool = pl.get("name") or ""
        if rows is None and k == "tool_call":
            if cid:
                call_names[cid] = tool
            else:
                untagged_call = True
        if not possible and pt_fast is not None:
            continue
        if pt in ("message", "agent_message"):
            txt = _text(pl)
        elif k == "tool_result":
            txt = pl.get("output") or ""
        else:
            txt = pl.get("arguments") or pl.get("input") or ""
        if not isinstance(txt, str):
            txt = json.dumps(txt, ensure_ascii=False)
        if k == "user" and _is_injected_user(txt):
            k = "injected"
        ts = _ms(d.get("timestamp")) if need_ts else 0
        if rows is not None:
            if not 0 <= idx < len(rows) or rows.k[idx] != k or rows.n[idx] != len(txt):
                raise ValueError("rollout block index changed")
            label = rows.l[idx]
        else:
            if k == "tool_result" and not tool:
                if cid:
                    tool = call_names.pop(cid, "")
                elif untagged_call or call_names:
                    # 无 ID 时需要 events.link_tools 依据请求顺序和用户边界配对。
                    raise ValueError("tool result requires ordered pairing")
            label = {"user": "用户输入", "assistant": "助手回复",
                     "tool_call": "工具参数 · %s" % tool,
                     "tool_result": "工具返回 · %s" % tool,
                     "injected": "系统提示"}[k]
        yield idx, {"k": k, "l": label, "t": txt, "n": len(txt), "ts": ts}


_PRESCAN_CHUNK = 512 * 1024


def _file_may_match(file_path, needles, fold):
    """整文件 L2 块级字节预筛（仅 .jsonl）。返回 False 严格保证零假阴性。"""
    if file_path.endswith((".zst", ".zstd")) or not needles:
        return True
    if any(b": " in n or b", " in n for n in needles):
        return True
    import mmap
    all_ascii = all(n.isascii() for n in needles)
    u_pat = b"\\u00" if all_ascii else b"\\u"
    single = needles[0] if len(needles) == 1 else None
    overlap = max(map(len, needles)) - 1
    try:
        with open(file_path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if not size:
                return False
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                for off in range(0, size, _PRESCAN_CHUNK):
                    chunk = mm[off:off + _PRESCAN_CHUNK + overlap]
                    # 含图片项的文件保守放行：图片占位文本（如「图片」「1024x800」）是运行时生成的，
                    # 原始字节里只有 input_image/image_url 标记；精确匹配由 candidate_blocks 在剥离后文本完成。
                    if b'"input_image"' in chunk or b'"image_url"' in chunk:
                        return True
                    if u_pat in chunk:
                        return True
                    hay = chunk.lower() if fold else chunk
                    if single is not None:
                        if single in hay:
                            return True
                    elif any(n in hay for n in needles):
                        return True
                # 检查极少数多段 message（[{"text":"Nee"},{"text":"dle"}] 可能跨段拼接）。
                checked, pos = 0, 0
                last_line_end = -1
                while True:
                    hit = mm.find(b'"message"', pos)
                    if hit < 0:
                        break
                    ls = mm.rfind(b"\n", 0, hit) + 1
                    le = mm.find(b"\n", hit)
                    if le < 0:
                        le = size
                    pos = le + 1
                    if le <= last_line_end:
                        continue
                    last_line_end = le
                    pt = _response_type(mm[ls:min(ls + 512, le)])
                    if pt != b"message":
                        continue
                    raw = mm[ls:le]
                    if raw.count(b'"text"') >= 2 or b'"input_text":' in raw:
                        checked += 1
                        if checked > 64:
                            return True
                        try:
                            d = json.loads(raw.decode("utf-8", "replace"))
                            pl = d.get("payload") if isinstance(d, dict) else None
                            if isinstance(pl, dict):
                                txt_b = _text(pl).encode("utf-8", "replace")
                                if _line_may_match(txt_b, needles, fold, overlap):
                                    return True
                        except (ValueError, RecursionError):
                            return True
                return False
    except (OSError, ValueError):
        return True


def reasoning_summaries_may_match(file_path, needles, fold):
    """保守预筛：rollout 中是否存在可见 summary 切片可能命中检索词的 reasoning 行。

    按换行对齐 512 KB 分块直接跳过无 reasoning/summary 标记的块及明确空 summary=[] 行
    （不做整块 .lower() 复制，避免常见短词在密文块上产生双倍扫描开销），仅检查 summary 数组
    字节片（不扫描 encrypted_content 密文），兼顾稳定耗时与零假阳性/零假阴性。
    """
    if not file_path or not needles:
        return False
    overlap = max(map(len, needles)) - 1
    all_ascii = all(n.isascii() for n in needles)
    u_pat = b"\\u00" if all_ascii else b"\\u"

    def _raw_hit(raw):
        hb = raw[:512]
        top_t, pt, _ = _record_types(hb)
        if top_t != b"response_item":
            return False
        if pt != b"reasoning":
            if pt is not None or not _REASONING_TYPE_RX.search(raw[:1024]):
                return False
        if _is_empty_reasoning_summary(raw):
            return False
        seg = _reasoning_summary_slice(raw)
        if u_pat in seg:
            return True
        return _line_may_match(seg, needles, fold, overlap)

    try:
        if file_path.endswith((".zst", ".zstd")):
            for raw in _zlines(file_path):
                if raw and not raw.isspace() and b"reasoning" in raw[:1024] and _raw_hit(raw):
                    return True
            return False
        import mmap
        with open(file_path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if not size:
                return False
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                off = 0
                while off < size:
                    end = min(size, off + _PRESCAN_CHUNK)
                    if end < size:
                        nl = mm.find(b"\n", end)
                        end = size if nl < 0 else nl + 1
                    chunk = mm[off:end]
                    off = end
                    if b'"reasoning"' not in chunk or b'"summary"' not in chunk:
                        continue
                    has_spaced = (b'"type": "reasoning"' in chunk or b'"type":\t"reasoning"' in chunk
                                  or b'"type":\r' in chunk or b'"type":\n' in chunk)
                    if has_spaced:
                        matches = (m.start() for m in _REASONING_TYPE_RX.finditer(chunk))
                    else:
                        def _compact_hits(buf):
                            p = buf.find(b'"type":"reasoning"')
                            while p >= 0:
                                yield p
                                p = buf.find(b'"type":"reasoning"', p + 18)
                        matches = _compact_hits(chunk)
                    last_le = -1
                    clen = len(chunk)
                    for hit in matches:
                        if hit < last_le:
                            continue
                        ls = chunk.rfind(b"\n", 0, hit) + 1
                        le = chunk.find(b"\n", hit)
                        if le < 0:
                            le = clen
                        last_le = le
                        if hit - ls >= 1024:
                            continue
                        sp = chunk.find(b'"summary":[]', hit, min(le, hit + 160))
                        if sp > hit and chunk[sp - 1] in (44, 123):
                            continue
                        if _raw_hit(chunk[ls:le]):
                            return True
    except (OSError, ValueError, RuntimeError):
        return True
    return False


def search_blocks_early(file_path, term, needles, fold, max_rows, hit_fn):
    """Codex JSONL / .jsonl.zst 单趟检索，收满配额即停。"""
    if not file_path or not needles or not term:
        return "fallback", None
    try:
        if not _file_may_match(file_path, needles, fold):
            return "empty", []
        rows = []
        may_have_turn = False
        for idx, b in candidate_blocks(file_path, needles, fold, need_ts=False):
            txt = b["t"]
            mpos, _ = hit_fn(txt, term, 1)
            if b["k"] == "user" and not may_have_turn and (mpos or " " in term):
                may_have_turn = bool(hit_fn(" ".join(txt.split())[:120], term, 1)[0])
            if mpos:
                rows.append((idx, b["k"], b["l"], len(txt), txt, mpos[0]))
                if max_rows and len(rows) >= max_rows:
                    return "full", rows
        if may_have_turn:
            return "done", rows
        return ("complete" if rows else "empty"), rows
    except (OSError, ValueError, RuntimeError):
        return "fallback", None


def find_blocks_fast(file_path, term, needles, fold, max_hits, max_parts,
                     part_chars, qenc, sid, ws, hit_fn):
    """Codex JSONL / .jsonl.zst 行级 /find，按块汇总所有命中位置。"""
    if not file_path or not needles or not term:
        return None
    try:
        if not _file_may_match(file_path, needles, fold):
            return []
        rows = []
        for idx, b in candidate_blocks(file_path, needles, fold, need_ts=False):
            txt = b["t"]
            mpos, capped = hit_fn(txt, term, max_hits)
            if not mpos:
                continue
            parts = sorted(set(mp // part_chars for mp in mpos))
            lo = max(0, mpos[0] - 60)
            hi = min(len(txt), mpos[0] + len(term) + 90)
            rows.append({
                "kind": "block", "sid": sid, "ws": ws, "idx": idx,
                "label": b["l"], "btype": b["k"], "chars": len(txt),
                "count": len(mpos), "capped": capped,
                "positions": mpos[:5], "parts": parts[:max_parts],
                "parts_total": len(parts), "pos": mpos[0],
                "snippet": txt[lo:hi],
                "href": "/s/%s/b/%d?part=%d&%s" % (sid, idx, parts[0], qenc),
            })
        return rows
    except (OSError, ValueError, RuntimeError):
        return None


# ------------------------------------------------ 按需读取块内嵌图片（只查主分片原文件）
# 图片 base64 在解析前已被 strip_image_payloads 剥离，不进入 ctx / Bloom / 索引；
# 只有显式查询某个块的图片时，才按块号定位主分片的那一行原始 JSON 并解码图片。
# 该过程不修改 parse() 产物与索引 schema，也不缓存图片字节。
IMAGE_MAX_BYTES = 20 * 1024 * 1024
BLOCK_IMAGES_MAX = 50


class BlockImageError(Exception):
    """块图片请求不可满足：reason 为 range / mismatch / url / oversized / unsupported。"""

    def __init__(self, reason, message=""):
        super().__init__(message or reason)
        self.reason = reason


def _sniff_image_mime(raw):
    """按魔数识别可安全内联的位图格式，避免把未知主动内容当图片返回。"""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


def _decode_block_line(raw):
    """解码未经剥离的原始 JSONL 行；保留内嵌 base64，失败返回 None。"""
    if not raw:
        return None
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        d = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        try:
            d = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            return None
    except (ValueError, RecursionError):
        return None
    return d if isinstance(d, dict) else None


def _raw_block_info(d):
    """未剥离原始行对应的 (块分类, 标签, 时间戳)；非块行返回 None，口径与 parse() 一致。"""
    if not isinstance(d, dict) or d.get("type") != "response_item":
        return None
    pl = d.get("payload")
    if not isinstance(pl, dict):
        return None
    pt = pl.get("type")
    if pt == "message":
        role = pl.get("role") or "assistant"
        k = {"user": "user", "assistant": "assistant"}.get(role, "injected")
        if k == "user" and _is_injected_user(_text(pl)):
            k = "injected"
        label = {"user": "用户输入", "assistant": "助手回复", "injected": "系统提示"}[k]
    elif pt in _BLOCK_KIND and _BLOCK_KIND[pt]:
        k = _BLOCK_KIND[pt]
        label = {"tool_call": "工具参数 · %s" % (pl.get("name") or ""),
                 "tool_result": "工具返回 · %s" % (pl.get("name") or ""),
                 "injected": "系统提示"}[k]
    else:
        return None
    return k, label, _ms(d.get("timestamp"))


def _verify_block_line(d, expect_ts, expect_label, expect_kind):
    info = _raw_block_info(d)
    if info is None:
        return None
    k, label, ts = info
    if expect_kind is not None and k != expect_kind:
        return None
    if expect_label is not None and label != expect_label:
        return None
    if expect_ts is not None and ts != expect_ts:
        return None
    return info


def _read_line_at(path, offset):
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return None
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            raw = fh.readline()
    except OSError:
        return None
    return raw.rstrip(b"\r\n") if raw else None


def _locate_block_line_exact(path, idx, expect_ts, expect_label, expect_kind):
    count = 0
    for off, raw, _pt in _iter_block_lines(path, False, offsets=True):
        d = _decode_block_line(raw)
        if d is None:
            continue
        info = _raw_block_info(d)
        if info is None:
            continue
        if count == idx:
            hit = _verify_block_line(d, expect_ts, expect_label, expect_kind)
            if hit is None:
                raise BlockImageError("mismatch", "block index does not match source file; refresh the session")
            return off, hit, d
        count += 1
    raise BlockImageError("range", "block index out of range")


def _locate_block_line(path, idx, expect_ts, expect_label, expect_kind, offset_hint=None):
    """定位主分片第 idx 块的原始行，返回 (offset, (kind, label, ts), payload)。"""
    if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0:
        raise BlockImageError("range", "block index out of range")
    if offset_hint is not None and not path.endswith((".zst", ".zstd")):
        raw = _read_line_at(path, offset_hint)
        if raw:
            d = _decode_block_line(raw)
            hit = _verify_block_line(d, expect_ts, expect_label, expect_kind)
            if hit is not None:
                return offset_hint, hit, d.get("payload") or {}
    count = 0
    for off, raw, pt in _iter_block_lines(path, False, offsets=True):
        d = None
        if pt is None:
            d = _decode_block_line(raw)
            if _raw_block_info(d) is None:
                continue
        if count == idx:
            if d is None:
                d = _decode_block_line(raw)
            hit = _verify_block_line(d, expect_ts, expect_label, expect_kind)
            if hit is None:
                break
            return off, hit, d.get("payload") or {}
        count += 1
    return _locate_block_line_exact(path, idx, expect_ts, expect_label, expect_kind)


def _split_image_url(u, item_type, detail):
    if u.startswith("data:image/"):
        comma = u.find(",")
        if comma > 0:
            header = u[5:comma]
            parts = header.split(";")
            mime = parts[0].strip().lower()
            if any(p.strip().lower() == "base64" for p in parts[1:]):
                return "base64", u[comma + 1:], mime, item_type, detail
    return "url", u, None, item_type, detail


def _image_entry_payload(it):
    """把单个图片项归一为 (kind, value, media_type, item_type, detail)。"""
    tp = it.get("type")
    item_type = tp if isinstance(tp, str) else None
    detail = it.get("detail") if isinstance(it.get("detail"), str) else None
    if tp == "image":
        src = it.get("source")
        if isinstance(src, dict):
            st = src.get("type")
            if st == "base64" and isinstance(src.get("data"), str):
                mt = src.get("media_type") if isinstance(src.get("media_type"), str) else None
                return "base64", src["data"], mt, item_type, detail
            if st == "url" and isinstance(src.get("url"), str):
                return "url", src["url"], None, item_type, detail
    u = it.get("image_url")
    if isinstance(u, dict):
        u = u.get("url")
    if not isinstance(u, str):
        u = it.get("url")
    if not isinstance(u, str):
        return None
    return _split_image_url(u, item_type, detail)


def _iter_payload_image_payloads(pl):
    """按出现顺序产出消息 content / 工具 output 中的图片载荷。"""
    pt = pl.get("type")
    if pt in ("message", "agent_message"):
        src = pl.get("content")
    elif pt in ("function_call_output", "custom_tool_call_output"):
        src = pl.get("output")
    else:
        return

    def walk(val, depth):
        if depth > 8:
            return
        if isinstance(val, list):
            for it in val:
                yield from walk(it, depth + 1)
            return
        if not isinstance(val, dict):
            return
        tp = val.get("type")
        src_obj = val.get("source")
        is_img = (tp in _IMAGE_TYPES or "image_url" in val
                  or (isinstance(src_obj, dict) and src_obj.get("type") in ("base64", "url")
                      and str(src_obj.get("media_type") or val.get("media_type") or "").startswith("image/")))
        if is_img:
            payload = _image_entry_payload(val)
            if payload is not None:
                yield payload
            return
        for key in ("content", "output", "result", "items", "parts"):
            child = val.get(key)
            if isinstance(child, (list, dict)):
                yield from walk(child, depth + 1)

    yield from walk(src, 0)


def _decode_base64_image(b64_str, media_type, item_type, detail, max_bytes):
    clean = "".join(b64_str.split())
    if not clean:
        return None
    ref = {"kind": "base64"}
    if item_type:
        ref["type"] = item_type
    if detail:
        ref["detail"] = detail
    mime = (media_type or "").strip().lower()
    est = len(clean) * 3 // 4
    if est > max_bytes:
        ref.update(bytes=est, oversized=True, downloadable=False)
        if mime:
            ref["mime"] = mime
        return ref, None
    try:
        raw = base64.b64decode(clean, validate=False)
    except (ValueError, binascii.Error):
        return None
    if not raw:
        return None
    sn = _sniff_image_mime(raw)
    fmt = sn[1] if sn else (mime.split("/", 1)[1].split("+", 1)[0]
                            if mime.startswith("image/") else "image")
    b64_bytes = clean.encode("ascii", "ignore")
    dims = _decode_img_dims(fmt, b64_bytes)
    meta = _img_meta_bytes(fmt.encode("ascii", "ignore"), b64_bytes).decode("ascii")
    ref.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
               mime=(sn[0] if sn else (mime or "application/octet-stream")),
               format=fmt, meta=meta, downloadable=bool(sn))
    if dims is not None:
        ref["width"], ref["height"] = dims
    if not sn:
        ref["note"] = "unsupported image data"
    return ref, raw


def _collect_payload_images(pl, max_images, max_bytes):
    refs = []
    truncated = False
    for payload in _iter_payload_image_payloads(pl):
        if len(refs) >= max_images:
            truncated = True
            break
        kind, value, media_type, item_type, detail = payload
        if kind == "base64":
            got = _decode_base64_image(value, media_type, item_type, detail, max_bytes)
        else:
            ref = {"kind": "url", "url": value, "downloadable": False}
            if item_type:
                ref["type"] = item_type
            if detail:
                ref["detail"] = detail
            got = (ref, None)
        if got is not None:
            refs.append(got[0])
    return refs, truncated


def read_block_images(path, idx, *, expect_ts=None, expect_label=None, expect_kind=None,
                      offset_hint=None, max_images=BLOCK_IMAGES_MAX, max_bytes=IMAGE_MAX_BYTES):
    """按块号读取 Codex 主分片原始行并返回内嵌图片元信息（不含 base64）。

    只读源文件，不经过 strip_image_payloads，不写缓存与索引。
    """
    off, hit, pl = _locate_block_line(path, idx, expect_ts, expect_label, expect_kind, offset_hint)
    k, label, ts = hit
    refs, truncated = _collect_payload_images(pl, max_images, max_bytes)
    images = []
    for i, ref in enumerate(refs):
        row = {"i": i}
        row.update(ref)
        images.append(row)
    return {"offset": off, "kind": k, "label": label, "ts": ts,
            "images": images, "count": len(images), "truncated": truncated}


def read_block_image_data(path, idx, n, *, expect_ts=None, expect_label=None, expect_kind=None,
                          offset_hint=None, max_images=BLOCK_IMAGES_MAX, max_bytes=IMAGE_MAX_BYTES):
    """按块号与块内序号读取单张内嵌位图的原始字节。

    返回 (raw_bytes, mime, sha256, format)；不可取时抛 BlockImageError。
    """
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise BlockImageError("range", "image index out of range")
    _off, _hit, pl = _locate_block_line(path, idx, expect_ts, expect_label, expect_kind, offset_hint)
    seen = 0
    for payload in _iter_payload_image_payloads(pl):
        kind, value, media_type, item_type, detail = payload
        if kind == "base64":
            got = _decode_base64_image(value, media_type, item_type, detail, max_bytes)
            if got is None:
                continue
            ref, raw = got
            if seen == n:
                if ref.get("oversized"):
                    raise BlockImageError("oversized", "image exceeds size limit")
                if raw is None or not ref.get("downloadable"):
                    raise BlockImageError("unsupported", "embedded image is not a supported PNG/JPEG/GIF/WebP bitmap")
                return raw, ref["mime"], ref["sha256"], ref["format"]
            seen += 1
            if seen >= max_images:
                break
        else:
            if seen == n:
                raise BlockImageError("url", "image is an external URL reference, not embedded base64")
            seen += 1
            if seen >= max_images:
                break
    raise BlockImageError("range", "image index out of range")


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
