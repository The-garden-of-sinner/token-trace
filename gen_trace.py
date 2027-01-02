#!/usr/bin/env python3
# gen_trace.py —— 把 WorkBuddy 会话 jsonl 渲染成逐次调用的 token 轨迹页
# 用法: ./gen_trace.py [jsonl 路径] [-o 输出.html]
#   不给路径则取 ~/.workbuddy/projects/**/*.jsonl 里最近修改的一个
#
# 两个设计约束（都是踩出来的）：
# 1. 每次调用都要重建「这次请求实际看到的完整上下文」，否则看不到缓存命中了什么。
# 2. 输出必须是纯静态 HTML —— 依赖 <script> 的版本在托管预览里根本不执行。
import heapq
import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

from collections import Counter

from core import events
import pricing      # 刊例价估算：会话级成本按各模型输入占比分摊 hit/pout

try:
    from core.bloom import BloomBuilder, bloom_from_raw_bytes
    from core import index_cache as _IC
    from core.text import _ms, est_tokens, day_key, add_day_usage, _CJK_RE
except ImportError:
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from core.bloom import BloomBuilder, bloom_from_raw_bytes
    from core import index_cache as _IC
    from core.text import _ms, est_tokens, day_key, add_day_usage, _CJK_RE

SR = re.compile(r"<system-reminder[^>]*>(.*?)</system-reminder>", re.S)
MAX_TEXT = 3000      # 块字典里存的上限（全文）
PREVIEW = 600        # 调用内部就地展开时的预览长度
INLINE_BLOCKS = 3    # 每次调用就地展开几块，其余跳到字典
MAX_CALLS = 150      # 单页最多渲染多少次调用，超出只留最近这些
CHIP = {"hit": "已命中", "miss": "未命中", "part": "部分命中", "none": "无计费"}


def trim(ctx, calls, turns, limit=MAX_CALLS):
    """超大会话只保留最近 limit 次调用，ctx 同步裁掉用不到的前缀"""
    if not limit or len(calls) <= limit:
        return ctx, calls, turns, 0
    drop = len(calls) - limit
    keep = [dict(c) for c in calls[drop:]]   # 浅拷贝，避免改到调用方持有的记录
    # 有压缩时，窗口内最早的可见起点可能早于窗口第一次调用的 ctxN（摘要块在前面），
    # 要从那里裁才能留住完整的可见区间；无压缩则沿用原来的 ctxN 起点。
    positive_vf = [c.get("vf", 0) for c in keep if c.get("vf", 0) > 0]
    start = min(keep[0]["ctxN"], min(positive_vf)) if positive_vf else keep[0]["ctxN"]
    ctx2 = ctx[start:]
    for c in keep:
        c["ctxN"] -= start
        c["vf"] = max(0, c.get("vf", 0) - start)
    keep_turns = {c["turn"] for c in keep}
    turns2 = [t for t in turns if t["i"] in keep_turns]
    return ctx2, keep, turns2, drop


def data_dir():
    """WorkBuddy 数据目录，跨平台。

    优先级：WORKBUDDY_HOME 环境变量 > ~/.workbuddy >（仅 Windows）APPDATA/LOCALAPPDATA。
    Windows 版客户端的数据目录是 %USERPROFILE%\\.workbuddy，与 Linux/macOS 同构，
    所以 Path.home() 在两边都能直接命中；后两个候选用于非默认安装。
    """
    override = os.environ.get("WORKBUDDY_HOME")
    if override:
        return Path(override)
    base = Path.home() / ".workbuddy"
    if (base / "projects").is_dir():
        return base
    if os.name == "nt":
        for var in ("APPDATA", "LOCALAPPDATA"):
            d = os.environ.get(var)
            if d and (Path(d) / "WorkBuddy" / "projects").is_dir():
                return Path(d) / "WorkBuddy"
    return base


def iter_jsonl_with_stat():
    """用 os.scandir 递归列出全部本地会话 jsonl 及其 stat（Windows 复用 FindNextFileW 零二次 stat）。"""
    root = str(data_dir() / "projects")
    out = []
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            it = os.scandir(cur)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.name.endswith(".jsonl"):
                        if e.is_file(follow_symlinks=False):
                            out.append((e.path, e.stat(follow_symlinks=False)))
                        elif e.is_file():
                            out.append((e.path, e.stat()))
                    elif e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                except OSError:
                    continue
    out.sort(key=lambda x: x[0])
    return out


def iter_jsonl():
    """递归列出全部会话 jsonl（跨平台，按路径有序）。"""
    for path, _st in iter_jsonl_with_stat():
        yield path


def db_uri(db):
    """生成本地 sqlite 的 file: 只读 URI。

    Windows 路径含反斜杠与盘符，直接拼 "file:%s?mode=ro" 会让 SQLite 报
    unable to open database file；Path.as_uri() 会转成 file:///C:/... 并
    percent-encode 空格与非 ASCII 字符。
    """
    return Path(db).resolve().as_uri() + "?mode=ro"


def _rows(path, stats=None):
    """逐行产出 (物理行号, 记录)；坏行跳过并计入 stats["skipped"]。

    行号从 1 起、按文件里的物理行计数（空行也占号），与 `data.split(b"\\n")`
    的下标严格对齐 —— 检索会把「行锚点」写进链接，点开时按同一口径反查块。
    """
    with open(path, encoding="utf-8", errors="replace") as fh:
        for ln, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            if line.startswith("\ufeff"):
                line = line[1:]
            try:
                row = _JDEC(line)
            except (ValueError, UnicodeError):
                row = None
            if isinstance(row, dict):
                yield ln, row
            elif stats is not None:
                stats["skipped"] += 1


def iter_rows(path, stats=None):
    """逐行产出 jsonl 记录；坏行跳过并计入 stats["skipped"]。

    WorkBuddy 以 append-only 方式写 jsonl，服务读取时末尾常是截断的半行。
    build() 与 scan_all() 共用本函数，保证两处容错口径一致。
    stats 由调用方传入，生成器结束后读取，避免为了计数把整个文件读进内存。
    """
    for _ln, row in _rows(path, stats):
        yield row


_CANON_MODEL_RE = re.compile(r"[-_\s]+")
_CANON_MODEL_CACHE = {}


def canon_model(s):
    """模型名归一：大小写不敏感，把 _ / 空格 / 连续 - 折叠成单个 -。

    只用于分组，不改变最终展示给人的写法。
    """
    if not s:
        return ""
    if type(s) is str:
        hit = _CANON_MODEL_CACHE.get(s)
        if hit is not None:
            return hit
        res = _CANON_MODEL_RE.sub("-", s.strip().lower())
        if len(_CANON_MODEL_CACHE) < 2048:
            _CANON_MODEL_CACHE[s] = res
        return res
    return _CANON_MODEL_RE.sub("-", str(s).strip().lower())


def model_bucket(pd):
    """从 providerData 取 (稳定分组键, 展示名)。

    providerData.model 是稳定的底层模型 ID（小写、规范），requestModelName
    是随客户端版本变化的展示名：同一个 deepseek-v4.1-flash 在本库里就写过
    DeepSeek-V4.1-Flash / Deepseek-V4.1-Flash / deepseek-v4.1-flash 三种。
    早期直接拿展示名当聚合键，会把一个模型拆成多份 —— 首页「按模型」构成环
    上同一模型出现三次，看起来像重复计数。有 model 时以它为分组键；
    老数据没有 model 时退回归一后的展示名。
    """
    mid = str(pd.get("model") or "").strip()
    disp = str(pd.get("requestModelName") or "").strip()
    if mid:
        return canon_model(mid), (disp or mid)
    if disp:
        return canon_model(disp), disp
    return "", ""


def merge_model_counter(counter):
    """合并同一模型的命名变体，展示名取输入 token 最多的那种写法。

    scan_all 已在解析层归一；服务端展示层再调一次，是为了兼容旧索引缓存、
    外部构造的 sessions，以及 Windows 端可能写入的其它大小写变体。
    """
    groups = {}
    for name, val in counter.items():
        key = canon_model(name) or "未知模型"
        g = groups.setdefault(key, {"total": 0, "votes": {}})
        g["total"] += val
        g["votes"][name] = g["votes"].get(name, 0) + val
    out = {}
    for g in groups.values():
        label = max(g["votes"], key=g["votes"].get)
        out[label] = out.get(label, 0) + g["total"]
    return out


def seg_user(text):
    if "<system-reminder" not in text:
        return text.strip(), []
    injected = [m.group(1).strip() for m in SR.finditer(text)]
    return SR.sub("", text).strip(), injected


# role=user 的消息并不都是真人输入：WorkBuddy 会把后台任务通知、压缩摘要与
# 系统提醒也以 user 消息写进 jsonl，它们在轮列表里和真人提问混在一起。
# 判定只依赖解析时已在手的字段，不新增遍历、不读额外文件。
USER_KIND_LABEL = {
    "user": "用户消息", "task": "后台任务", "compact": "压缩摘要",
    "injected": "系统注入", "other": "内部消息",
}
_WB_STOP = {"end_turn": "completed", "cancelled": "aborted", "interrupted": "aborted",
            "error": "failed", "refusal": "completed"}


def user_kind(text, prov, plain, inj):
    """给一条 role=user 消息归类，返回 USER_KIND_LABEL 的键。

    顺序有意义：压缩摘要与后台任务通知同时也带 isMeta，必须先判。
    """
    if prov.get("isCompacted") or prov.get("isSummary") or "<cb_summary" in text:
        return "compact"
    if "<task-notification" in text or "<task-id>" in text:
        return "task"
    if prov.get("isMeta"):
        return "injected"
    if prov.get("startsNewUserRequest") or "<user_query" in text:
        return "user"
    if not plain and inj:
        return "injected"
    return "other"


def user_disp(kind, text, plain):
    """列表里显示的一句可读摘要；q 保留原文（含 XML）供全文检索，不动口径。"""
    if kind == "task":
        tid = re.search(r"<task-id>\s*([^<]+?)\s*</task-id>", text)
        status = re.search(r"<status>\s*([^<]+?)\s*</status>", text)
        summary = re.search(r"<summary>\s*(.*?)\s*</summary>", text, re.S)
        bits = ["后台任务通知"]
        if tid:
            bits.append(tid.group(1).strip())
        if status:
            bits.append(status.group(1).strip())
        out = " · ".join(bits)
        if summary:
            # 原始通知里含 &quot; 之类实体，先还原再交给页面 esc，避免显示成字面量
            txt = re.sub(r"\s+", " ", html.unescape(summary.group(1))).strip()
            out += " · " + txt[:48]
        return out
    if kind == "compact":
        return "上下文压缩摘要 · 历史被替换为摘要（约 %s 字）" % format(len(plain), ",")
    if kind == "injected":
        return "系统注入（本轮没有用户输入正文）"
    return re.sub(r"</?user_query>", "", plain or "").replace("\n", " ").strip()[:120]


def text_of(msg):
    out = []
    for k in ("content", "rawContent"):
        v = msg.get(k)
        if isinstance(v, list):
            for it in v:
                if isinstance(it, dict) and it.get("text"):
                    out.append(it["text"])
    o = msg.get("output")
    if isinstance(o, dict) and o.get("text"):
        out.append(o["text"])
    elif isinstance(o, list):
        for it in o:
            if isinstance(it, dict) and it.get("text"):
                out.append(it["text"])
    return "\n".join(out)


def clip(s):
    return s if len(s) <= MAX_TEXT else s[:MAX_TEXT] + f"\n…（共 {len(s):,} 字，此处显示前 {MAX_TEXT} 字）"


def brief(args):
    """从工具调用参数里抠出最能代表这次调用的那一项，用于结果块回显"""
    if not args:
        return ""
    d = args
    if isinstance(args, str):
        try:
            d = json.loads(args)
        except Exception:
            return args.strip().replace("\n", " ")[:120]
    if not isinstance(d, dict):
        return str(d)[:120]
    for k in ("command", "file_path", "notebook_path", "pattern", "query", "glob", "url", "path"):
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().replace("\n", " ")
    for v in d.values():
        if isinstance(v, str) and v.strip():
            return v.strip().replace("\n", " ")
        if isinstance(v, list) and v and isinstance(v[0], str):
            return v[0].strip().replace("\n", " ")
    return ""


# 首页只需要这几类行：调用（usage / agent / 子代理）、用户消息（轮次）、
# 标题与元数据。function_call_result（占 55.6% 字节）、reasoning（10.5%）、
# file-history-snapshot（3.1%）对首页零贡献，不必付 json.loads 的代价。
_LIGHT_TYPES = frozenset((b"function_call", b"message", b"ai-title", b"session-meta",
                            b"credit-usage", b"model-usage", b"resend-fork-notice"))
# 行首的类型字段。真实 WorkBuddy 行首是 {"id":"...","parentId":"...","timestamp":...,"type":"...","providerData":{...}}
# （type 在 ~120 B 处），固件 / 手写样本可能把 type 放行首且带空格，因此统一用正则在头 400 B 定位。
_TYPE_RX = re.compile(rb'"type"\s*:\s*"([a-z_-]+)"')
_RAW_DECODER = json.JSONDecoder()
_JDEC = _RAW_DECODER.decode


def _loads_bytes(raw_b):
    """直接 UTF-8 decode + JSONDecoder.decode，跳过 json.loads(bytes) 的 detect_encoding 开销。"""
    if raw_b.startswith(b"\xef\xbb\xbf"):
        raw_b = raw_b[3:]
    try:
        return _JDEC(raw_b.decode("utf-8"))
    except UnicodeDecodeError:
        try:
            return _JDEC(raw_b.decode("utf-8", "replace"))
        except (ValueError, UnicodeError):
            return None
    except (ValueError, UnicodeError):
        return None
_LINE_END_BRACE = (b"}\n", b"}\r\n", b"}")
_HEAVY_RX = re.compile(rb',\s*"(?:arguments|content|rawContent|output|snapshot)"\s*:')
_STR_CLOSE_RX = re.compile(rb'"[,}]')
_AGENT_FAST_RX = re.compile(rb'"agent"\s*:\s*"([^"\\]+)"')
_TS_FAST_RX = re.compile(rb'"timestamp"\s*:\s*(?:"([^"\\]+)"|(\d+(?:\.\d+)?))')
_LEAN_SKIP_TYPES = frozenset((b"reasoning", b"file-history-snapshot"))


def _scan_acc(sc, d):
    """索引摘要的逐行累加：build(scan=True) 与 scan_light 共用，保证同口径。

    models 用 model_bucket 的稳定分组键（不是 model_of 的原始模型名）。
    """
    t = d.get("type")
    pu = d.get("providerData") or {}
    if not sc["first_ts"]:
        sc["first_ts"] = _ms(d.get("timestamp"))
    a = pu.get("agent")
    if a:
        sc["agent_votes"][a] = sc["agent_votes"].get(a, 0) + 1
    if pu.get("isSubAgent"):
        sc["is_sub"] = True
    if not sc["root"] and pu.get("rootRequestId"):
        sc["root"] = str(pu["rootRequestId"])
    if t == "function_call" and d.get("name") == "Agent":
        sc["agent_calls"].append(_ms(d.get("timestamp")))
        if pu.get("conversationRequestId"):
            sc["agent_reqs"].append(str(pu["conversationRequestId"]))
    elif t == "message" and d.get("role") == "user":
        sc["turns"] += 1
    elif t == "ai-title" and not sc["ai"]:
        sc["ai"] = d.get("aiTitle") or ""
    if t == "function_call":
        # 无 usage 的调用不计入（与 scan_file 的 continue 等价，但这里不能
        # continue —— 下面还要建块）。
        ru2 = pu.get("rawUsage") or {}
        pt = ru2.get("prompt_tokens", 0)
        if pt:
            sc["calls"] += 1
            sc["pin"] += pt
            u2 = (d.get("message") or {}).get("usage") or {}
            h = ru2.get("prompt_cache_hit_tokens")
            if h is None:
                h = u2.get("cache_read_input_tokens")
            sc["hit"] += h or 0
            sc["pout"] += ru2.get("completion_tokens", 0)
            sc["credit"] += ru2.get("credit") or 0
            dk = day_key(_ms(d.get("timestamp")))
            key, label = model_bucket(pu)
            add_day_usage(sc["days"], sc["day_models"], sc["_day_usage"], dk, key, pt, h,
                          ru2.get("completion_tokens"), ru2.get("credit"))
            if key:
                sc["models"][key] = sc["models"].get(key, 0) + pt
                if label:
                    vs = sc["votes"].setdefault(key, {})
                    vs[label] = vs.get(label, 0) + pt


def _scan_new(path):
    """索引摘要的初始结构（build 与 scan_light 共用）。"""
    sc = {"turns": 0, "calls": 0, "credit": 0, "pin": 0, "pout": 0, "hit": 0,
          "models": {}, "votes": {}, "days": {}, "day_models": {}, "_day_usage": {},
          "agent_votes": {}, "is_sub": False, "root": "", "first_ts": 0,
          "agent_calls": [], "agent_reqs": [], "ai": "",
          "skipped": 0, "miss": 0, "rate": 0.0, "agent": "cli"}
    sc["is_sub"] = os.path.basename(path)[:-6].startswith("agent-")
    return sc


def _scan_finish(sc, skipped_count):
    """收尾：与 scan_file 的返回字段一一对应（agent 取票数最多的那个）。"""
    sc["skipped"] = skipped_count
    sc["miss"] = sc["pin"] - sc["hit"]
    sc["rate"] = (sc["hit"] / sc["pin"]) if sc["pin"] else 0.0
    votes = sc.pop("agent_votes", {})
    sc["agent"] = max(votes, key=votes.get) if votes else "cli"
    return sc


def _buf_ends_brace(buf, pos, end):
    """O(1) 零拷贝检查 buf[pos:end] 去掉尾部空白/换行后是否以 `}` 结尾。"""
    e = end
    while e > pos and buf[e - 1] in (10, 13, 32, 9):
        e -= 1
    return e > pos and buf[e - 1] == 125


def _quote_unescaped(buf, q):
    """判断 buf[q] 处的引号是否未被奇数个反斜杠转义。"""
    if q <= 0 or buf[q - 1] != 92:
        return True
    bs = 0
    j = q - 1
    while j >= 0 and buf[j] == 92:
        bs += 1
        j -= 1
    return (bs & 1) == 0


def _extract_tail_cache_read(buf, p_start, end, cand):
    """仅当 rawUsage 缺少 prompt_cache_hit_tokens 时，从行尾 message.usage 提取缓存命中数。"""
    pu = cand.get("providerData")
    ru = pu.get("rawUsage") if isinstance(pu, dict) else None
    if not (isinstance(ru, dict) and ru.get("prompt_tokens") and ru.get("prompt_cache_hit_tokens") is None):
        return True
    t0 = end - 4096 if end - p_start > 4096 else p_start
    p_cr = buf.rfind(b'"cache_read_input_tokens":', t0, end)
    if p_cr < 0 and t0 > p_start:
        p_cr = buf.rfind(b'"cache_read_input_tokens":', p_start, end)
    if p_cr < 0:
        return True
    p_u = buf.rfind(b'"usage":{', p_start if p_cr - 512 < p_start else p_cr - 512, p_cr)
    if p_u < 0:
        return False
    p_m = buf.rfind(b'"message":{', p_start if p_u - 512 < p_start else p_u - 512, p_u)
    if p_m < 0:
        return False
    vstart = p_cr + 26
    vend = vstart + 32 if end - vstart > 32 else end
    try:
        val, _ = _RAW_DECODER.raw_decode(buf[vstart:vend].decode("ascii"))
    except Exception:
        return False
    if type(val) is not int:
        return False
    cand["message"] = {"usage": {"cache_read_input_tokens": val}}
    return True


def _fast_cut_fc_reasoning(buf, pos, end, type_end):
    """跳过真实 WorkBuddy function_call 中位于 providerData 中部的巨型 reasoning 字符串。

    合法 JSON 字符串内不允许出现未转义引号，因此第一个未转义的 `",` 或 `"}` 必为
    reasoning 的精确闭合引号，不会跳过任何同级键（如 queuePosition / model / agent）。
    """
    if not _buf_ends_brace(buf, pos, end):
        return None
    lim1k = pos + 1024 if end - pos > 1024 else end
    p_r = buf.find(b'"reasoning":"', type_end, lim1k)
    if p_r < 0:
        return None
    p_close = -1
    for m in _STR_CLOSE_RX.finditer(buf, p_r + 13, end):
        q = m.start()
        if _quote_unescaped(buf, q):
            p_close = q
            break
    if p_close < 0:
        return None
    if buf[p_close + 1] == 44 and (p_close + 2 >= end or buf[p_close + 2] != 34):
        return None
    lim_arg = p_close + 4096 if end - p_close > 4096 else end
    p_arg = buf.find(b',"arguments":', p_close, lim_arg)
    if p_arg < 0:
        return None
    try:
        cand = _JDEC((buf[pos:p_r + 13] + buf[p_close:p_arg] + b"}").decode("utf-8"))
    except Exception:
        return None
    if not isinstance(cand, dict) or cand.get("type") != "function_call":
        return None
    pu = cand.get("providerData")
    if not isinstance(pu, dict) or "timestamp" not in cand:
        return None
    if "name" not in cand and buf.find(b'"Agent"', pos, end) >= 0:
        return None
    if not _extract_tail_cache_read(buf, p_arg, end, cand):
        return None
    return cand


def _fast_cut_msg_tail(buf, pos, end, type_end):
    """跳过真实 WorkBuddy message 中位于 providerData 之前的巨型 content 字段。"""
    if not _buf_ends_brace(buf, pos, end):
        return None
    lim600 = pos + 600 if end - pos > 600 else end
    p_cnt = buf.find(b',"content":', type_end, lim600)
    if p_cnt < 0:
        return None
    t0 = end - 4096 if end - p_cnt > 4096 else p_cnt
    p_pd = buf.rfind(b',"providerData":{', t0, end)
    if p_pd < 0:
        return None
    try:
        cand = _JDEC((buf[pos:p_cnt] + buf[p_pd:end]).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(cand, dict) or cand.get("type") != "message" or "timestamp" not in cand or "role" not in cand:
        return None
    return cand


def _fast_cut_head(buf, pos, end, typ, type_end):
    """单次 C json.loads 截断解析大行前部元数据，跳过 arguments/content/snapshot 正文。

    真实 WorkBuddy 行布局为 {"id":...,"parentId":...,"timestamp":...,"type":...,
    "providerData":{...},"name"|"role":...,"arguments"|"content":<几十KB>}：
    在 type_end..pos+4096 找大字段分隔符，拼 `}` 调一次 json.loads。
    若截断点误落入嵌套对象/字符串内部，json.loads 必定因括号未闭合失败，自动尝试
    下一个命中（最多 2 次）或返回 None 回退完整 json.loads —— 数学上不可能误解。
    """
    if not _buf_ends_brace(buf, pos, end):
        return None
    lim4k = pos + 4096 if end - pos > 4096 else end
    typ_s = typ.decode("ascii")
    dec = _RAW_DECODER.raw_decode
    d = None
    tries = 0
    cut_end = pos
    for hm in _HEAVY_RX.finditer(buf, type_end, lim4k):
        tries += 1
        try:
            cand, _ = dec((buf[pos:hm.start()] + b"}").decode("utf-8"))
        except Exception:
            if tries >= 2:
                break
            continue
        if isinstance(cand, dict) and cand.get("type") == typ_s:
            d = cand
            cut_end = hm.start()
            break
        if tries >= 2:
            break
    if d is None:
        return None
    if "providerData" not in d and buf.find(b'"providerData"', pos, end) >= 0:
        return None
    if "timestamp" not in d and buf.find(b'"timestamp"', pos, end) >= 0:
        return None
    if typ == b"function_call":
        if "name" not in d and buf.find(b'"Agent"', pos, end) >= 0:
            return None
        if not _extract_tail_cache_read(buf, cut_end, end, d):
            return None
    elif typ == b"message":
        if "role" not in d and (buf.find(b'"role":"user"', pos, end) >= 0
                                or buf.find(b'"role": "user"', pos, end) >= 0):
            return None
    return d


def _fast_cut_light(buf, pos, end, typ, type_end):
    """scan_light 统一大行快解入口：优先处理 reasoning 居中的 function_call，再走通用前部截断。"""
    if typ == b"function_call":
        d = _fast_cut_fc_reasoning(buf, pos, end, type_end)
        if d is not None:
            return d
        return _fast_cut_head(buf, pos, end, typ, type_end)
    d = _fast_cut_head(buf, pos, end, typ, type_end)
    if d is not None:
        return d
    return _fast_cut_msg_tail(buf, pos, end, type_end)


def scan_light(path):
    """首页够用的轻量索引摘要：零拷贝 mmap + 前部元数据快解。

    用 _TYPE_RX 在头 400 B 定位行类型（适配真实 WorkBuddy 与任意字段顺序）：
    - function_call_result / reasoning / file-history-snapshot 等在 mmap 上零拷贝跳过
      （不把 ~69% 字节拷贝到 Python 堆）；
    - 超长 function_call / message（>1 KB）走 _fast_cut_head 跳过 arguments / content
      正文，非常规行自动回退 json.loads，保证与全量扫描 0 差异。
    """
    import mmap as _mmap
    sc = _scan_new(path)
    bad = 0
    _rx = _TYPE_RX
    _lt = _LIGHT_TYPES
    _acc = _scan_acc
    with open(path, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        if not size:
            return _scan_finish(sc, 0)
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
                    lim400 = pos + 400 if end - pos > 400 else end
                    m = _rx.search(mm, pos, lim400)
                    if m is not None:
                        typ = m.group(1)
                        if typ not in _lt:
                            if (sc["first_ts"] and _buf_ends_brace(mm, pos, end)
                                    and _json_top_depth_one(mm[pos:m.start()], m.start() - pos)):
                                pos = end + 1
                                continue
                        elif end - pos > 1024 and typ in (b"function_call", b"message"):
                            d = _fast_cut_light(mm, pos, end, typ, m.end())
                            if d is not None:
                                _acc(sc, d)
                                pos = end + 1
                                continue
                    d = _loads_bytes(mm[pos:end])
                    if isinstance(d, dict):
                        _acc(sc, d)
                    else:
                        bad += 1
                    pos = end + 1
            finally:
                mm.close()
            return _scan_finish(sc, bad)
        for raw in fh:
            if not raw or raw.isspace():
                continue
            m = _rx.search(raw, 0, 400)
            if m is not None:
                typ = m.group(1)
                if typ not in _lt:
                    if (sc["first_ts"] and raw.endswith(_LINE_END_BRACE)
                            and _json_top_depth_one(raw, m.start())):
                        continue
                elif len(raw) > 1024 and typ in (b"function_call", b"message"):
                    d = _fast_cut_light(raw, 0, len(raw), typ, m.end())
                    if d is not None:
                        _acc(sc, d)
                        continue
            d = _loads_bytes(raw)
            if isinstance(d, dict):
                _acc(sc, d)
            else:
                bad += 1
    return _scan_finish(sc, bad)


def _strip_fc_reasoning(raw, type_end):
    """移除 function_call 中未使用的 providerData.reasoning 正文，保留合法 JSON。

    build() 与 _scan_acc() 均不读取 providerData.reasoning；跳过它可免去 ~50% 的
    function_call 字节解码与 json.loads。任何边界异常原样返回 raw 走完整解析。
    """
    n = len(raw)
    lim = type_end + 2048 if n - type_end > 2048 else n
    p_r = raw.find(b'"reasoning":"', type_end, lim)
    if p_r < 0:
        return raw
    p_pd = raw.find(b'"providerData":{', type_end, p_r)
    if p_pd < 0 or raw.find(b'"arguments":', type_end, p_r) >= 0:
        return raw
    for m in _STR_CLOSE_RX.finditer(raw, p_r + 13, n):
        q = m.start()
        if _quote_unescaped(raw, q):
            if raw[q + 1] == 44 and (q + 2 >= n or raw[q + 2] != 34):
                return raw
            if q - (p_r + 13) > 64:
                return raw[:p_r + 13] + raw[q:]
            return raw
    return raw


def _fast_reasoning_row(raw, m_start, m_end):
    """从 reasoning 行快速提取 _scan_acc 所需的 timestamp 与 providerData.agent（零 json.loads）。"""
    n = len(raw)
    lim_pd = m_end + 1024 if n - m_end > 1024 else n
    p_pd = raw.find(b'"providerData":{', m_end, lim_pd)
    if p_pd < 0:
        return None
    lim_ag = p_pd + 800 if n - p_pd > 800 else n
    # 定位 providerData 之后的正文大字段起点，把所有检查限定在 providerData 小窗口内（零全文扫描）
    p_end = -1
    for heavy in (b',"content":', b',"rawContent":'):
        ph = raw.find(heavy, p_pd, lim_ag)
        if ph >= 0 and (p_end < 0 or ph < p_end):
            p_end = ph
    if p_end < 0:
        return None
    if (raw.find(b'"rawUsage"', p_pd, p_end) >= 0
            or raw.find(b'"isSubAgent"', p_pd, p_end) >= 0
            or raw.find(b'"rootRequestId"', p_pd, p_end) >= 0):
        return None
    am = _AGENT_FAST_RX.search(raw, p_pd, p_end)
    if am is None:
        return None
    ts_val = None
    tm = _TS_FAST_RX.search(raw, 0, m_start)
    if tm is not None:
        if tm.group(1) is not None:
            ts_val = tm.group(1).decode("ascii", "ignore")
        else:
            nb = tm.group(2)
            ts_val = float(nb) if b"." in nb else int(nb)
    return {"type": "reasoning", "timestamp": ts_val,
            "providerData": {"agent": am.group(1).decode("utf-8", "replace")}}


def _fast_fcr_lean_row(raw, m_end):
    """lean=True 时截去 function_call_result 尾部未使用的 providerData.toolResult 与 _meta。

    仅在 lean=True 下调用（非 lean 路径的 events.exit_code/is_tool_error 会读 toolResult）。
    若截断后非合法 JSON 或缺少正文键，返回 None 自动回退完整解析。
    """
    n = len(raw)
    p_pd = raw.rfind(b',"providerData":{')
    if p_pd <= m_end or n - p_pd <= 256:
        return None
    if (raw.find(b'"rawUsage"', p_pd) >= 0
            or raw.find(b'"isSubAgent"', p_pd) >= 0
            or raw.find(b'"rootRequestId"', p_pd) >= 0):
        return None
    row = _loads_bytes(raw[:p_pd] + b"}")
    if not isinstance(row, dict) or row.get("type") != "function_call_result":
        return None
    if ("output" not in row and "content" not in row and "text" not in row
            and (raw.find(b'"output"', p_pd) >= 0 or raw.find(b'"content"', p_pd) >= 0
                 or raw.find(b'"text"', p_pd) >= 0)):
        return None
    lim_ag = p_pd + 600 if n - p_pd > 600 else n
    am = _AGENT_FAST_RX.search(raw, p_pd, lim_ag)
    if am is not None:
        row["providerData"] = {"agent": am.group(1).decode("utf-8", "replace")}
    elif raw.find(b'"agent"', p_pd) >= 0:
        return None
    return row


def _rows_lean(path, stats=None, *, lean=True, scan=True):
    """只需上下文块时跳过或轻量提取 reasoning / file-history-snapshot / 冗余载荷。

    - reasoning / file-history-snapshot：不入 ctx；无 scan 时直接跳过，有 scan 时
      免 json.loads 提取 agent/timestamp 或走 _fast_cut_head；
    - function_call：剥离未使用的 providerData.reasoning 正文；
    - function_call_result（仅 lean=True）：截去尾部未使用的 providerData.toolResult 与 _meta。
    任何非常规行自动回退完整 _loads_bytes，保证与全量扫描逐字段 0 差异。
    """
    with open(path, "rb") as fh:
        for ln, raw in enumerate(fh, 1):
            if not raw or raw.isspace():
                continue
            if raw.endswith(_LINE_END_BRACE):
                m = _TYPE_RX.search(raw, 0, 400)
                if m is not None:
                    typ = m.group(1)
                    if ln > 1 and typ in _LEAN_SKIP_TYPES and _json_top_depth_one(raw, m.start()):
                        if not scan or b'"providerData"' not in raw:
                            continue
                        if typ == b"reasoning":
                            d = _fast_reasoning_row(raw, m.start(), m.end())
                            if d is not None:
                                yield ln, d
                                continue
                        if len(raw) > 1024:
                            d = _fast_cut_head(raw, 0, len(raw), typ, m.end())
                            if d is not None:
                                yield ln, d
                                continue
                    elif len(raw) > 1024:
                        if typ == b"function_call":
                            stripped = _strip_fc_reasoning(raw, m.end())
                            if stripped is not raw:
                                row = _loads_bytes(stripped)
                                if isinstance(row, dict):
                                    yield ln, row
                                    continue
                        elif lean and typ == b"function_call_result":
                            row = _fast_fcr_lean_row(raw, m.end())
                            if row is not None:
                                yield ln, row
                                continue
            row = _loads_bytes(raw)
            if isinstance(row, dict):
                yield ln, row
            elif stats is not None:
                stats["skipped"] += 1


def build(path, full=False, tokens=True, rows=None, lean=False, scan=False, file_hint=None, bloom=None,
          keep_outputs=True):
    """返回 (ctx, calls, meta, turns)。

    path 支持伪路径 codex:// / zcode:// / dsh:// / antigravity://<sid>，交给 sources.bridge 解析；
    其余按 WorkBuddy 的 jsonl 路径处理。

    ctx 是「按时间顺序进入上下文的内容块」，只放会作为历史重发给模型的东西：
      user / injected  → 用户消息
      tool_call        → 助手发出的工具调用
      tool_result      → 工具返回
      assistant        → 助手的最终回答
    reasoning 不进 ctx（多数实现不回传），只作为输出展示。

    full=False（默认）：块正文与输出截到 MAX_TEXT，供纯静态单页使用，体积可控。
    full=True：保留全文，供后端服务按需分片读取，内容零丢失。
    双模式下 n 都是原文的真实字数，统计口径一致。

    lean=True：块只留 k/l/n/ts/e，正文与命令摘要留空。统计派生只用长度与类型，
    所以摘要扫描可以不背正文（46 MB 会话的 ctx 从几十 MB 降到几十 KB）。此时
    calls 的 out 也不再收集 —— 拿它去渲染页面会得到空正文，只能用于统计。

    keep_outputs=False：WorkBuddy 操作分析仅需完整 ctx，不留调用输出中的思考等正文。

    scan=True：顺带算索引摘要（原来 scan_file() 的那套字段），塞进
    meta["_scan"]。索引与统计共用同一次遍历，省掉第二遍全量解析
    （实测全库 12.6 s 的重复劳动）。

    压缩感知：WorkBuddy 的自动压缩会把历史替换成一条 <cb_summary> 的 user 消息。
    jsonl 里旧消息仍然保留（append-only），但压缩后模型只看得到摘要 + 之后的对话。
    因此不删任何块（块索引 / 分片 / URL 全部不变），只给每次调用记 vf（visible_from，
    可见区间起点块号）与 compact（该调用是否紧随压缩）。所有统计用 [vf, ctxN)。
    """
    if isinstance(path, str) and path.startswith(
            ("codex://", "zcode://", "dsh://", "antigravity://", "opencode://")):
        from sources import bridge
        if path.startswith("codex://"):
            from sources import codex
            ctx, calls, meta, _ = codex.build(
                path, file_hint=file_hint, tokens=tokens, lean=lean, bloom=bloom,
                keep_outputs=keep_outputs)
            ctx, calls, meta, turns = bridge._turn_objects(ctx, calls, meta)
        else:
            ctx, calls, meta, turns = bridge.build(
                path, file_hint=file_hint, tokens=tokens, lean=lean, bloom=bloom)
        events.link_tools(ctx)
        if bloom is not None:
            for b in ctx:
                if b["t"]:
                    bloom.add(b["t"])
            for c in calls:
                for o in c.get("out") or ():
                    if o.get("text"):
                        bloom.add(o["text"])
            for t in turns:
                if t.get("q"):
                    bloom.add(t["q"])
        if not full:
            for b in ctx:
                b["t"] = clip(b["t"])
        if lean:
            for b in ctx:
                if b["t"]:
                    b["t"] = ""
                # 命令摘要留前 120 字：/rank 的块行要回显 $ 命令，全删就没得显示，
                # 全留则 9.5 万块的索引常驻又要多十几 MB。120 字足够辨认。
                # 截断前先按完整命令算好 shell 程序名 p，避免管道尾部程序丢失。
                if b.get("c"):
                    if (not b.get("p") and b["k"] == "tool_result"
                            and events.is_shell(b["l"])):
                        b["p"] = prog_of(b["c"])
                    b["c"] = b["c"][:120]
        return ctx, calls, meta, turns

    skipped = {"skipped": 0}
    meta = {}
    # scan=True 时顺带累加「索引摘要」（与 scan_file 同一口径）：
    # 索引扫描与统计派生共用这一遍，省掉第二遍全量 json.loads。
    sc = _scan_new(path) if scan else None
    ctx, calls, out_buf = [], [], []
    call_cmd = {}  # callId -> 该次调用的命令摘要，供结果块回显
    turns = []     # 一轮 = 一条用户消息触发的一串调用
    cur = None
    vf = 0         # 当前可见区间起点（最近一次压缩的摘要块号）
    cur_ln = 0     # 当前行号：随块一起存，供「行锚点」链接反查
    compactions = []
    # WorkBuddy 新版会写 acp-terminal-state（requestId 对应 conversationRequestId），
    # 是原生轮次终态；旧记录没有该类型，只把「带 message.usage 的完整最终答复
    # 且其后没有任何工具块」的轮次标为 inferred_final_reply，与原生终态严格区分。
    wb_turns, wb_starts, wb_replies, wb_closed = [], {}, {}, set()
    wb_reply_meta = {}
    wb_has_terminal = False

    def keep(s):
        return s if full else clip(s)

    def push(kind, label, text, cmd=""):
        # ts / e 随块一起存：ts 是这条消息写入上下文的时间（当前行的 timestamp），
        # e 是原文 token 估算。两者都只算一次，供块全文页、最贵块排名与按时间
        # 统计复用；调用处全在下面的逐行循环内，d 必定已绑定。
        # lean 时正文留空：统计派生只用 n/k/e，背正文纯属浪费。命令摘要留前
        # 120 字——/rank 的块行要回显 `$ 命令`，全删就只剩空列。
        is_shell = lean and cmd and events.is_shell(label)
        if bloom is not None and text:
            bloom.add(text)
        ctx.append({"k": kind, "l": label, "n": len(text),
                    "t": "" if lean else keep(text),
                    "c": (cmd[:120] if lean else cmd) if cmd else "",
                    "p": prog_of(cmd) if is_shell else "",
                    "ts": _ms(d.get("timestamp")), "ln": cur_ln,
                    "e": est_tokens(text) if tokens else 0})

        if not lean:
            ctx[-1]["turn"] = cur["i"] if cur else 0
            if kind in ("tool_call", "tool_result"):
                ctx[-1].update(tool=d.get("name") or "", cid=d.get("callId"))
                if kind == "tool_result":
                    ctx[-1]["exit_code"] = events.exit_code(d)
                    if d.get("status") == "incomplete":
                        ctx[-1]["tool_status"] = "incomplete"
                    elif events.is_tool_error(d):
                        ctx[-1]["tool_status"] = "error"
                    tec = events.tool_error_code(d)
                    if tec:
                        ctx[-1]["tool_error_code"] = tec
            if kind == "user" and cur:
                ctx[-1]["origin"] = cur["kind"]

    def usage_of(d):
        prov = d.get("providerData") or {}
        ru = prov.get("rawUsage") or {}
        u = (d.get("message") or {}).get("usage") or {}
        return prov, ru, u

    def model_of(prov):
        return prov.get("requestModelName") or prov.get("model") or "?"

    def val(*pairs):
        """按 (dict, key) 顺序取第一个非 None 值；0 是合法值，不能被 or 吃掉。"""
        for src, k in pairs:
            v = src.get(k)
            if v is not None:
                return v
        return 0

    if rows is not None:
        row_iter = rows
    elif lean or not keep_outputs:
        row_iter = _rows_lean(path, skipped, lean=lean, scan=scan)
    else:
        row_iter = _rows(path, skipped)
    for ln, d in row_iter:
        cur_ln = ln
        t = d.get("type")
        if sc is not None:
            _scan_acc(sc, d)
        if t == "session-meta" and not meta:
            meta = d
        elif t == "function_call":
            prov, ru, u = usage_of(d)
            rec = {
                "seq": len(calls) + 1,
                "ts": _ms(d.get("timestamp")),
                "model": model_of(prov),
                "tool": d.get("name") or "",
                "pin": val((ru, "prompt_tokens"), (u, "input_tokens")),
                "pout": val((ru, "completion_tokens"), (u, "output_tokens")),
                "hit": val((ru, "prompt_cache_hit_tokens"), (u, "cache_read_input_tokens")),
                "ctxN": len(ctx),
                "vf": vf,
                "out": [] if lean or not keep_outputs else out_buf[:],
                "credit": val((ru, "credit")),
                "turn": cur["i"] if cur else 0,
            }
            calls.append(rec)
            if cur:
                cur["n"] += 1
            out_buf = []
            args = d.get("arguments")
            if isinstance(args, str) and args.strip():
                # 零重排热路径：与 Codex / DSH 同口径，保留原始紧凑 JSON 字符串，不再对
                # 130 MB 工具参数做 json.dumps(indent=1) 重排（省掉 14%–17% 总耗时，且
                # 字符数更贴近真实发送给模型的上下文体积）。仅在需要 call_cmd 摘要或含
                # \uXXXX 转义时解码一次，确保中文检索与 /tools 程序归因不丢信息。
                cid = d.get("callId")
                has_uesc = "\\u" in args
                if cid or has_uesc:
                    try:
                        parsed = _JDEC(args)
                    except Exception:
                        parsed = None
                    if cid:
                        if events.is_shell(d.get("name")) and isinstance(parsed, dict):
                            call_cmd[cid] = events.command(parsed)
                        else:
                            call_cmd[cid] = (brief(parsed) if parsed is not None
                                         else args.strip().replace("\n", " "))
                    if has_uesc and parsed is not None:
                        try:
                            args = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
                        except Exception:
                            pass
                push("tool_call", f"调用 {d.get('name','')} 的参数", args)
                if not lean:
                    ctx[-1]["seq"] = rec["seq"]
        elif t == "reasoning":
            if not lean and keep_outputs:
                out_buf.append({"kind": "reasoning", "label": "思考", "text": keep(text_of(d))})
        elif t == "function_call_result":
            cmd = call_cmd.get(d.get("callId") or "", "")
            push("tool_result", f"工具结果 · {d.get('name') or ''}".strip(), text_of(d), cmd)
        elif t == "message" and d.get("role") == "user":
            raw = text_of(d)
            plain, inj = seg_user(raw)
            prov = d.get("providerData") or {}
            if prov.get("isCompacted"):
                # 压缩：历史被这条 <cb_summary> 摘要整体替换。旧块仍保留在 ctx 里
                # （全文可查、索引/分片/URL 全部不变），但之后的调用只看得到
                # 摘要块及后续内容。vf 指向摘要块自身，它不是「你的提问」。
                vf = len(ctx)
                compactions.append({
                    "at": vf,
                    "chars": len(plain) + sum(len(x) for x in inj),
                    "kind": prov.get("compactType") or "?",
                    "is_summary": bool(prov.get("isSummary")),
                    "ts": _ms(d.get("timestamp")),
                    "before_seq": len(calls),   # 压缩前最后一次调用序号
                })
            kind = user_kind(raw, prov, plain, inj)
            tid = prov.get("conversationRequestId") if kind == "user" else None
            if (isinstance(tid, str) and tid not in wb_starts
                    and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,160}", tid)):
                event = dict(kind="start", turn_id=tid, basis="acp_request",
                             at=len(ctx), ts=_ms(d.get("timestamp")))
                wb_starts[tid] = event
                wb_turns.append(event)
            cur = {"i": len(turns) + 1,
                   "q": re.sub(r"</?user_query>", "", plain or "（只有系统注入）").replace("\n", " ").strip()[:120],
                   "idx": len(ctx) if plain else None, "ts": _ms(d.get("timestamp")),
                   "n": 0, "inj": sum(len(x) for x in inj),
                   "kind": kind, "disp": user_disp(kind, raw, plain)}
            turns.append(cur)
            if bloom is not None and cur["q"]:
                bloom.add(cur["q"])
            if plain:
                # 块 k 保持 user：--kind user 检索的既定契约是同时能命中原请求、摘要与追问（见 test_cli #60）；
                # compose 构成统计通过 compose_cat(b) 把压缩摘要归入 injected，不占真人 user 份额。
                push("user", "压缩摘要" if prov.get("isCompacted") else "你的输入", plain)
            for x in inj:
                push("injected", "系统注入", x)
        elif t == "message" and d.get("role") == "assistant":
            prov, ru, u = usage_of(d)
            txt = text_of(d)
            calls.append({
                "seq": len(calls) + 1,
                "ts": _ms(d.get("timestamp")),
                "model": model_of(prov),
                "tool": "最终回答",
                "pin": val((ru, "prompt_tokens"), (u, "input_tokens")),
                "pout": val((ru, "completion_tokens"), (u, "output_tokens")),
                "hit": val((ru, "prompt_cache_hit_tokens"), (u, "cache_read_input_tokens")),
                "ctxN": len(ctx),
                "vf": vf,
                "out": [] if lean or not keep_outputs else out_buf + [{"kind": "assistant", "label": "回答",
                                                   "text": keep(txt)}],
                "credit": val((ru, "credit")),
                "turn": cur["i"] if cur else 0,
            })
            if cur:
                cur["n"] += 1
            out_buf = []
            push("assistant", "助手的回答", txt)
            reply_tid = prov.get("conversationRequestId")
            if isinstance(reply_tid, str) and reply_tid in wb_starts:
                wb_replies[reply_tid] = len(ctx) - 1
                wb_reply_meta[reply_tid] = (
                    len(ctx) - 1, _ms(d.get("timestamp")),
                    d.get("status") == "completed" and bool((d.get("message") or {}).get("usage")))
            if not lean:
                ctx[-1]["seq"] = len(calls)
                if keep_outputs:
                    calls[-1]["out"][-1]["idx"] = len(ctx) - 1
        elif t == "acp-terminal-state":
            wb_has_terminal = True
            tid = d.get("requestId") or d.get("rootRequestId")
            if tid in wb_starts and tid not in wb_closed:
                wb_closed.add(tid)
                stop = d.get("stopReason")
                event = dict(kind=_WB_STOP.get(stop, "unknown"), turn_id=tid,
                             basis="acp_" + str(stop or "unknown"), at=len(ctx),
                             ts=_ms(d.get("timestamp")))
                reply = wb_replies.get(tid)
                if reply is not None:
                    event["reply_idx"] = reply
                wb_turns.append(event)

    if not lean:
        events.link_tools(ctx)
    if skipped["skipped"]:
        meta["_skipped_lines"] = skipped["skipped"]
    if compactions:
        meta["_compactions"] = compactions
    if wb_turns and wb_has_terminal:
        meta["_turn_events"] = wb_turns
    elif wb_turns:
        # 5.12.3 之前的 WorkBuddy 没有 acp-terminal-state。这里只做弱推断：
        # 该轮最后一条助手块必须是 status=completed 且带 message.usage 的最终
        # 答复，并且该块之后到下一轮开始前没有任何工具调用/结果块。
        # 不满足的轮次不产出事件，仍由 turn_status 按「未见轮次结束信号」处理。
        inferred = []
        starts = sorted(wb_turns, key=lambda e: e["at"])
        for pos, start in enumerate(starts):
            tid = start["turn_id"]
            info = wb_reply_meta.get(tid)
            if not info:
                continue
            idx, reply_ts, ok = info
            if not ok or not (start["at"] <= idx < len(ctx)) or ctx[idx]["k"] != "assistant":
                continue
            stop = starts[pos + 1]["at"] if pos + 1 < len(starts) else len(ctx)
            if any(b["k"] in ("tool_call", "tool_result") for b in ctx[idx + 1:stop]):
                continue
            inferred.append(start)
            inferred.append(dict(kind="completed", turn_id=tid, basis="inferred_final_reply",
                                 at=idx + 1, ts=reply_ts, reply_idx=idx))
        if inferred:
            meta["_turn_events"] = inferred
    if sc is not None:
        # 收尾：与 scan_file 的返回字段一一对应（agent 取票数最多的那个）。
        meta["_scan"] = _scan_finish(sc, skipped["skipped"])
    return ctx, calls, meta, turns


COMPOSE_ORDER = ("tool_result", "injected", "user", "tool_call", "assistant")


def compose_cat(b):
    """compose / 趋势构成桶分类：压缩摘要归入 injected（替代历史的注入上下文），不计入真人 user。

    只改构成占比口径，不改块的 k（--kind user 仍需同时找到原请求与摘要）。
    lean 块不带 origin，故同时按 label「压缩摘要」识别（与 /rank 的 exclude_compact 同判据）。
    """
    if b["k"] == "user":
        if b.get("origin") == "compact" or (b.get("l") or "").startswith("压缩摘要"):
            return "injected"
    return b["k"]


def _block_uses(calls, n):
    """每个块被多少次调用携带：区间 [vf, ctxN) 做差分再求前缀和，O(块+调用)。"""
    diff = [0] * (n + 1)
    for c in calls:
        hi = min(c["ctxN"], n)
        lo = min(c.get("vf", 0), hi)
        if lo < hi:
            diff[lo] += 1
            diff[hi] -= 1
    out = [0] * n
    run = 0
    for i in range(n):
        run += diff[i]
        out[i] = run
    return out


def _tool_bucket(name):
    """工具名归一到主工具（`Bash×2` → `Bash`，空串等同「最终回答」）。"""
    t = (name or "").strip()
    if not t:
        return "最终回答"
    i = t.find("×")
    return t[:i] if i > 0 else t


def _result_tool(b):
    return b.get("tool") or b["l"].partition(" · ")[2].strip() or "(unknown)"


def peak_tool_result(ctx, calls):
    """找累计携带量最大的单个工具结果。分母与 /api/tools?view=carry 的同一工具一致。"""
    counted = _block_uses((c for c in calls if c["pin"]), len(ctx))
    totals = Counter()
    peak, idx = 0, None
    for i, b in enumerate(ctx):
        if b["k"] != "tool_result":
            continue
        weight = (b.get("e") or 0) * counted[i]
        totals[_result_tool(b)] += weight
        if weight > peak:
            peak, idx = weight, i
    if idx is None:
        return None
    b = ctx[idx]
    return {"idx": idx, "est": b["e"], "usage_uses": counted[idx],
            "usage_carry_tokens": peak, "tool_usage_carry_tokens": totals[_result_tool(b)]}


def tool_carry(ctx, calls, uses, counted=None):
    """按返回内容的来源统计携带量，与调用发出时的 usage 独立。"""
    if counted is None:
        counted = _block_uses((c for c in calls if c["pin"]), len(ctx))
    by_tool = {}
    for i, b in enumerate(ctx):
        if b["k"] != "tool_result":
            continue
        tool = _result_tool(b)
        item = by_tool.get(tool)
        if item is None:
            item = by_tool[tool] = dict(results=0, est=0, max_est=-1, uses=0, usage_uses=0,
                                        carry_tokens=0, usage_carry_tokens=0)
        est = b.get("e") or 0
        item["results"] += 1
        item["est"] += est
        item["uses"] += uses[i]
        item["usage_uses"] += counted[i]
        item["carry_tokens"] += est * uses[i]
        item["usage_carry_tokens"] += est * counted[i]
        if est > item["max_est"]:
            item.update(max_est=est, idx=i)
    return by_tool


def session_summary(ctx, calls, meta, turns, sid="", ws="", uses=None, call_costs=None):
    """把一次完整解析压成「全库统计需要的那一小块」（本机约 1 KB/会话）。

    与 trace_server 里 `Store._derive` + `_digest` 同口径，但它不依赖任何服务
    状态：索引扫描（scan_file）在自己的进程里就能算完，不必把 ctx 传回主进程，
    也让「索引扫描」与「统计派生」共用同一遍 json 解析。
    """
    n = len(ctx)
    pref = [0]
    for b in ctx:
        pref.append(pref[-1] + b["n"])

    cold = []
    prev = prev_vf = None
    for i, c in enumerate(calls):
        if not c["pin"]:
            continue
        r = c["hit"] / c["pin"]
        is_compact = c.get("reset_before") or (prev_vf is not None and c["vf"] != prev_vf)
        if prev is not None and prev > 0.8 and r < 0.5 and not is_compact:
            cold.append(i)
        prev, prev_vf = r, c["vf"]

    vis = [pref[c["ctxN"]] - pref[c.get("vf", 0)] for c in calls]
    sz = Counter()
    for b in ctx:
        sz[compose_cat(b)] += b["n"]
    billed = [c for c in calls if c["pin"]]
    tin = sum(c["pin"] for c in billed)
    thit = sum(c["hit"] for c in billed)

    dig = {
        "sid": sid, "ws": ws,
        "calls": len(billed), "turns": len(turns), "blocks": n,
        "chars": pref[-1], "pin": tin, "hit": thit, "miss": tin - thit,
        "pout": sum(c["pout"] for c in calls),
        "credit": sum(c.get("credit") or 0 for c in calls),
        "visible_peak": max(vis, default=0),
        "compactions": len(meta.get("_compactions", [])),
        "compose": {k: sz[k] for k in COMPOSE_ORDER},
        "cost": 0.0, "unpriced": 0,
        "cost_fresh": 0.0, "cost_cache": 0.0, "cost_out": 0.0,
        "tools": {},
        "cold": [], "top_calls": [], "top_blocks": [], "costly_blocks": [],
    }
    for i in cold:
        c = calls[i]
        dig["cold"].append({
            "sid": sid, "ws": ws, "seq": c["seq"], "ts": c["ts"],
            "pin": c["pin"], "hit": c["hit"],
            "rate": (c["hit"] / c["pin"]) if c["pin"] else 0,
            "credit": c.get("credit") or 0,
            "cost": pricing.cost_cny(c["model"], c["pin"], c["hit"], c["pout"],
                                     c.get("ts")) or 0.0})
    ranked = []
    parts_fn = pricing.cost_parts_cny
    for ci, c in enumerate(calls):
        parts = parts_fn(c["model"], c["pin"], c["hit"], c["pout"], c.get("ts"))
        cost = None if parts is None else parts[0] + parts[1] + parts[2]
        cost_v = cost or 0.0
        if call_costs is not None:
            call_costs.append(0.0 if parts is None else parts[3])
        dig["cost"] += cost_v
        dig["unpriced"] += 1 if cost is None else 0
        if parts:
            dig["cost_fresh"] += parts[0]
            dig["cost_cache"] += parts[1]
            dig["cost_out"] += parts[2]
        name = _tool_bucket(c["tool"])
        tb = dig["tools"].get(name)
        if tb is None:
            tb = dig["tools"][name] = {"calls": 0, "pin": 0, "hit": 0, "pout": 0,
                                       "fresh": 0, "cost": 0.0}
        tb["calls"] += 1
        tb["pin"] += c["pin"]
        tb["hit"] += c["hit"]
        tb["pout"] += c["pout"]
        tb["fresh"] += max(0, c["pin"] - c["hit"])
        tb["cost"] += cost_v
        ranked.append((cost_v, -ci, c))
    for cost, _neg_ci, c in heapq.nlargest(5, ranked, key=lambda x: (x[0], x[1])):
        dig["top_calls"].append({"sid": sid, "ws": ws, "seq": c["seq"],
                                 "credit": c.get("credit") or 0, "cost": cost,
                                 "pin": c["pin"],
                                 "rate": (c["hit"] / c["pin"]) if c["pin"] else 0,
                                 "tool": c["tool"]})
    for _n, neg_i, b in heapq.nlargest(
            3, ((b["n"], -i, b) for i, b in enumerate(ctx)),
            key=lambda x: (x[0], x[1])):
        dig["top_blocks"].append({"sid": sid, "idx": -neg_i, "chars": b["n"],
                                  "kind": b["k"], "label": b["l"]})
    if uses is None:
        uses = _block_uses(calls, n)
    counted = _block_uses(billed, n)
    dig["tool_carry"] = tool_carry(ctx, calls, uses, counted)
    costs = []
    for i, b in enumerate(ctx):
        est = b.get("e") or (b["n"] // 3)
        costs.append((est * uses[i], i, est, uses[i], b))
    for cost, i, est, u, b in heapq.nlargest(3, costs, key=lambda x: (x[0], x[1])):
        dig["costly_blocks"].append({"sid": sid, "idx": i, "kind": b["k"],
                                     "label": b["l"], "est": est, "users": u,
                                     "usage_uses": counted[i],
                                     "usage_carry_tokens": est * counted[i],
                                     "cost": cost, "carry_tokens": cost})
    return dig


def build_lines(path, line_nos, full=True, tokens=False):
    """只解析指定行（候选行），返回这些行产出的块（块上带 ln）。

    检索只需要「命中所在的那几行」，不需要整份文件：本机 535 MB 语料里候选行
    通常只占 4%（`计划` 1710 行 / 21.4 MB），而 json.loads 是 42 MB/s —— 把
    「整文件解码」换成「只解码候选行」就是行级提速的全部来源。

    line_nos 是 1 起的物理行号，口径与 _rows() / data.split(b"\\n") 严格一致。
    只解析给定行，因此 calls 的 out 缓冲、vf（压缩边界）、call_cmd（callId→命令）
    这些**跨行状态**不完整：它只用来产出块（块的类型、标签、字数、行号都只依赖
    本行），不能拿来算统计或渲染调用页。
    """
    want = sorted({int(x) for x in line_nos if int(x) >= 1})
    if not want:
        return [], [], {}, []
    max_want = want[-1]
    want_set = set(want)
    rows = []
    with open(path, "rb") as fh:
        for ln, raw_line in enumerate(fh, 1):
            if ln > max_want:
                break
            if ln not in want_set:
                continue
            raw = raw_line.strip()
            if not raw:
                continue
            try:
                row = _loads_bytes(raw)
            except (ValueError, UnicodeError):
                continue
            if isinstance(row, dict):
                rows.append((ln, row))
    return build(path, full=full, tokens=tokens, rows=rows)


# 行级块数判定：只读行首几百字节，不碰 arguments 里的 130 MB 正文。
# `"type"`/`"role"` 在每行开头几十字节内（实测 < 120 B），取不到就返回 None
# 让调用方退回整份解码 —— 宁可慢，不能算错块号。
_TY_RX = re.compile(br'"type"\s*:\s*"([a-zA-Z_-]+)"')
_ROLE_RX = re.compile(br'"role"\s*:\s*"([a-zA-Z_-]+)"')
_JSON_OUT_RX = re.compile(br'["{}]')
_WS_B = (32, 9, 13, 10)


def _json_top_depth_one(buf, limit):
    """确认 buf[:limit] 结束时位于顶层 JSON 对象内（深度 1 且不在字符串内）。"""
    if (b"\\" not in buf[:limit] and buf.count(b"{", 0, limit) == 1
            and buf.count(b"}", 0, limit) == 0
            and (buf.count(b'"', 0, limit) & 1) == 0):
        return True
    depth = 0
    pos = 0
    out_s = _JSON_OUT_RX.search
    find = buf.find
    while pos < limit:
        m = out_s(buf, pos, limit)
        if not m:
            return depth == 1
        c = m.group(0)[0]
        pos = m.end()
        if c == 123:
            depth += 1
        elif c == 125:
            depth -= 1
        else:
            # 字符串内用 C 层 find 跳至下一个引号，再按连续反斜杠奇偶判定是否转义。
            while True:
                q = find(b'"', pos, limit)
                if q < 0:
                    return False
                bs = q - 1
                while bs >= pos and buf[bs] == 92:
                    bs -= 1
                pos = q + 1
                if ((q - 1 - bs) & 1) == 0:
                    break
    return depth == 1


def _args_blocks(raw, partial=False):
    """function_call 是否产出块：arguments 是非空字符串就 1，否则 0。

    arguments 是本机语料里最大的一块内容（约 130 MB），为算块数去 json.loads
    整行等于白扔一次全量解码。这里只看值的前 64 字节：能在 64 字节里找到闭合
    引号就精确解码这一小段，找不到就说明字符串至少 64 字，绝不可能是纯空白。

    raw 是该行的字节切片（平均 4.3 KB）：在切片上用 bytes.find 比在 mmap 上
    反复 find 快一个量级（后者实测 114 MB/s，全库要 1.1 s）。partial=True 时
    表示仅传入行头片段，边界截断或未找到键返回 None 交由调用方回退整行。
    """
    n = len(raw)
    k = raw.find(b'"arguments"')
    if k < 0:
        return None if partial else 0  # build(): args 不是非空字符串 → 不出块
    # 确认 "arguments" 处于顶层 JSON 对象键位置，避免误匹配嵌套对象或字符串内文本
    if k > 0 and raw[k - 1] == 92:
        return None
    pk = k - 1
    while pk >= 0 and raw[pk] in _WS_B:
        pk -= 1
    if pk < 0 or raw[pk] not in (123, 44):     # '{' or ','
        return None
    if not _json_top_depth_one(raw, k):
        return None
    p = k + 11
    while p < n and raw[p] in _WS_B:
        p += 1
    if p >= n or raw[p] != 58:         # ':'
        return None
    p += 1
    while p < n and raw[p] in _WS_B:
        p += 1
    if p >= n:
        return None
    if raw[p] != 34:                    # 非字符串（null / 数字 / 对象）→ 0
        return 0
    q = p + 1
    if q < n and raw[q] == 34:         # ""
        return 0
    if partial and q + 64 >= n:
        return None
    seg = raw[q:q + 64]
    close = -1
    has_non_ws = False
    i = 0
    while i < len(seg):
        c = seg[i]
        if c == 92:                    # 反斜杠：\uXXXX/空白转义不计为非空白，避免误判 \u0020 长空白串
            if i + 1 >= len(seg):
                break
            nxt = seg[i + 1]
            if nxt == 117:             # \uXXXX 可能编码空白，跳过 6 字节（畸形时 close=-1 自动回退）
                i += 6
                continue
            if nxt not in (110, 114, 116, 102, 98):  # 非 \n \r \t \f \b（如 \" \\ \/）
                has_non_ws = True
            i += 2
            continue
        if c == 34:
            close = i
            break
        if c not in _WS_B:
            has_non_ws = True
        i += 1
    if close < 0:
        return 1 if has_non_ws else None   # 前 64 字节全空白时回退精确解码
    try:
        val = json.loads(b'"' + seg[:close] + b'"')
    except (ValueError, UnicodeError):
        return None
    return 1 if val.strip() else 0


def _line_blocks(mm, start, end):
    """一行 jsonl 会产出几个上下文块；判不准时返回 None（上层整份解码）。

    规则与 build() 逐条对应：
      function_call        → arguments 是非空字符串 ? 1 : 0
      function_call_result → 1
      message/assistant    → 1
      message/user         → (剔掉 system-reminder 后还有正文 ? 1 : 0) + 注入段数
      其余（session-meta / reasoning / file-history-snapshot / ai-title …）→ 0

    user 行必须真正解码：块数取决于「成对标签剔除后是否还有非空正文」，而正文
    里可以引用标签名本身（本项目自己的对话就出现过），任何数标记的启发式都会
    被这种自我指涉的语料击穿。好在 user 行只占 5.9% 字节，其余行只看行首。
    """
    if end <= start:
        return 0
    if mm[start] in _WS_B and not mm[start:end].strip():
        return 0
    if not _buf_ends_brace(mm, start, end):
        return None                    # 截断/非对象行交由上层解码保持与 _rows() 严格一致
    head = mm[start:min(end, start + 512)]
    m = _TY_RX.search(head)
    if not m:
        return None                    # 行首没有 type：可能不是常规记录，交给解码
    if m.start() > 0 and head[m.start() - 1] == 92:
        return None
    if not _json_top_depth_one(head, m.start()):
        return None
    t = m.group(1)
    if t == b"function_call":
        if end - start > 4096:
            res = _args_blocks(mm[start:start + 4096], partial=True)
            if res is not None:
                return res
        return _args_blocks(mm[start:end])
    if t == b"function_call_result":
        return 1
    if t == b"message":
        r = _ROLE_RX.search(head, m.end())
        if not r:
            return None
        if r.start() > 0 and head[r.start() - 1] == 92:
            return None
        if not _json_top_depth_one(head, r.start()):
            return None
        role = r.group(1)
        if role == b"assistant":
            return 1
        if role != b"user":
            return 0
        try:
            d = json.loads(mm[start:end].decode("utf-8", "replace").lstrip("\ufeff").strip())
        except (ValueError, UnicodeError):
            return 0                   # 坏行：_rows() 也会跳过它
        if not isinstance(d, dict):
            return 0
        plain, inj = seg_user(text_of(d))
        return (1 if plain else 0) + len(inj)
    return 0


def line_prefix(path, upto=0):
    """扫一遍文件，返回 (starts, cum)；判不准时返回 None。

    starts[i] 是第 i+1 行的字节起点（空行也占号，与 _rows() 的行号一致），
    cum[i] 是第 i+1 行**之前**累计产出的块数。于是第 ln 行（1 起）里的第 k 个块
    （1 起）全局块号就是 cum[ln-1] + k - 1，与 build() 的 ctx 下标严格一致。
    这样检索不必整份解码也能给出精确块号，URL 与列表语义都不用改。

    upto>0 只算到第 upto 行：检索只关心最后一个候选行之前的块数，后面的行
    产不产块与它无关，能省掉一部分扫描与 user 行解码。
    """
    import mmap as _mmap
    from array import array
    starts, cum = array("q"), array("i")
    total = 0
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if not size:
                return starts, cum
            mm = _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ)
            try:
                pos = 0
                while pos < size:
                    q = mm.find(b"\n", pos)
                    end = q if q >= 0 else size
                    starts.append(pos)
                    cum.append(total)
                    n = _line_blocks(mm, pos, end)
                    if n is None:
                        return None
                    total += n
                    if upto and len(starts) >= upto:
                        break
                    pos = end + 1
            finally:
                mm.close()
    except (OSError, ValueError):
        return None
    return starts, cum


SHELL_SKIP = {"sudo", "env", "time", "nohup", "command", "exec", "eval", "builtin"}
SHELL_CTRL = {"cd", "export", "set", "source", ".", "for", "if", "while",
              "case", "do", "done", "then", "else", "fi", "esac", "[", "{"}
SHELL_DECOR = {"echo", "printf", ":"}


_PROG_SPLIT_RE = re.compile(r";|&&|\|\||\||\n")
_PROG_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def day_key_of(ts):
    """毫秒时间戳 → 本地日期字符串（复用 core.text.day_key 的 15 分钟分桶缓存）。"""
    return day_key(ts)


def prog_of(cmd):
    """从 shell 命令摘要里 best-effort 抽「实际程序名」。

    跳过 cd/export/控制流前缀段（本机 1345 条命令以 `cd <dir> &&` 开头），
    以及后面还有实质命令的装饰性 echo 段。非 shell 内容由调用方过滤。

    必须吃**未截断**的完整命令：截到 120 字后管道末尾的程序会被砍掉
    （实测 progs 的 sort 从 7 次变成 2 次）。所以索引扫描时就算好存起来。
    """
    if not cmd or "://" in cmd[:12]:
        return ""
    s = cmd.strip()
    if not s:
        return ""
    n_s = len(s)
    pos = 0
    for m in _PROG_SPLIT_RE.finditer(s):
        seg = s[pos:m.start()].strip()
        pos = m.end()
        if not seg:
            continue
        toks = seg.split()
        i = 0
        nt = len(toks)
        while i < nt and (toks[i] in SHELL_SKIP or _PROG_ENV_RE.match(toks[i])):
            i += 1
        if i >= nt or toks[i] in SHELL_CTRL:
            continue
        p = os.path.basename(toks[i]).lstrip("(\\")
        if not p or p[0] in "-'\"$#" or len(p) > 40:
            continue
        if p in SHELL_DECOR:
            # 只有后面还有非空段时才跳过装饰性 echo/printf/:
            if pos < n_s and s[pos:].strip():
                # 检查剩余部分是否真的包含非空有效段
                rest = s[pos:]
                if any(x.strip() for x in _PROG_SPLIT_RE.split(rest)):
                    continue
        return p
    if pos < n_s:
        seg = s[pos:].strip()
        if seg:
            toks = seg.split()
            i = 0
            nt = len(toks)
            while i < nt and (toks[i] in SHELL_SKIP or _PROG_ENV_RE.match(toks[i])):
                i += 1
            if i < nt and toks[i] not in SHELL_CTRL:
                p = os.path.basename(toks[i]).lstrip("(\\")
                if p and p[0] not in "-'\"$#" and len(p) <= 40:
                    return p
    return "(shell 控制流)"


def cmd_html(b, n=0):
    """回显这次工具调用实际执行的指令 —— 折叠状态下也可见。n=0 表示不截断"""
    c = (b.get("c") or "").strip()
    if not c:
        return ""
    s = c if not n or len(c) <= n else c[:n] + "…"
    return f'<span class="cmd">$ {html.escape(s)}</span>'


def block(b, state):
    """就地展开的块 —— 预览版，正文截到 PREVIEW，完整内容在页尾字典里"""
    t = b["t"]
    if len(t) > PREVIEW:
        t = t[:PREVIEW] + f"\n…（仅预览前 {PREVIEW} 字，完整内容见文末字典）"
    return (f'<details class="blk {state} {b["k"]}">'
            f'<summary><span class="hd1"><span class="chip {state}">{CHIP[state]}</span>'
            f'<b>{html.escape(b["l"])}</b><span class="sz">{b["n"]:,} 字</span>'
            f'<span class="hint2">展开原文</span></span>{cmd_html(b, 180)}</summary>'
            f'<pre>{html.escape(t)}</pre></details>')


def block_head(b, state, idx):
    """超出同屏上限的块 —— 保留入口，正文放到页尾的块字典里，点击跳转"""
    return (f'<div class="refrow {state}">'
            f'<span class="hd1"><span class="chip {state}">{CHIP[state]}</span>'
            f'<a href="#blk-{idx}">{html.escape(b["l"])}</a>'
            f'<span class="sz">{b["n"]:,} 字</span>'
            f'<span class="hint2">跳到块字典</span></span>{cmd_html(b)}</div>')


def dict_html(ctx):
    """页尾的上下文块字典 —— 每块只出现一次，用 :target 展开，无需脚本"""
    rows = []
    for i, b in enumerate(ctx):
        rows.append(f'<div class="dict {b["k"]}" id="blk-{i}">'
                    f'<div class="dh"><a class="dg" href="#blk-{i}" title="点这里展开这一块">#{i}</a>'
                    f'<b>{html.escape(b["l"])}</b>'
                    f'<span class="sz">{b["n"]:,} 字</span>'
                    f'<a class="totop" href="#top">↑ 顶部</a></div>'
                    f'{cmd_html(b)}'
                    f'<pre>{html.escape(b["t"])}</pre></div>')
    return "".join(rows)


def body_html(ctx, c):
    """重建这次调用实际带上的完整上下文，并标出缓存边界。

    压缩后历史被替换，可见区间是 [vf, ctxN)；旧块仍留在 ctx 里供字典全文检索，
    但不再算进这次请求。块字典的编号用绝对下标，切片后要补回偏移。
    """
    lo = c.get("vf", 0)
    blocks = ctx[lo:c["ctxN"]]
    if not blocks:
        return '<p class="none">无历史消息块（首轮系统提示词未写入对话日志，已计入输入 Token）。</p>'
    total = sum(b["n"] for b in blocks)
    ratio = (c["hit"] / c["pin"]) if c["pin"] else None

    parts = []
    if ratio is None:
        parts.append(f'<p class="tot">本次带上 {len(blocks)} 块 / {total:,} 字 · '
                     f'这次没有独立的 usage 记录（同一响应内的并列调用）</p>')
        cut = None
    else:
        parts.append(f'<p class="tot">本次带上 {len(blocks)} 块 / {total:,} 字 · '
                     f'缓存命中 {ratio:.1%} · 接口报输入 {c["pin"]:,} token'
                     f'<br><span class="fine">输入 Token 含系统提示与工具定义，与正文字符数非 1:1 对应。</span></p>')
        cut = total * ratio

    if lo:
        parts.append('<p class="fine">发生过上下文压缩：%d 个旧块已被摘要替换，'
                     '不再计入本次可见上下文（仍可在页尾字典查全文）。</p>' % lo)
    acc, split_done, hit_n, hit_sz, miss_n = 0, False, 0, 0, 0
    hit_rows, miss_rows = [], []
    for off, b in enumerate(blocks):
        idx = lo + off
        start = acc
        acc += b["n"]
        if cut is None:
            state = "none"
        elif acc <= cut:
            state = "hit"
        elif start >= cut:
            state = "miss"
        else:
            state = "part"
        if state == "hit":
            hit_n += 1
            hit_sz += b["n"]
        else:
            if not split_done:
                hit_rows.append(f'<p class="agg">前面 {hit_n} 块 / {hit_sz:,} 字命中缓存（已折叠）</p>')
                if cut is not None:
                    hit_rows.append('<div class="split">缓存边界 · 往下是本次未命中</div>')
                split_done = True
            miss_rows.append(block(b, state) if miss_n < INLINE_BLOCKS else block_head(b, state, idx))
            miss_n += 1
    if miss_n > INLINE_BLOCKS:
        miss_rows.append(f'<p class="agg">未命中共 {miss_n} 块（已展开前 {INLINE_BLOCKS} 块，'
                         f'其余请点击标题跳转至文末字典查看）。</p>')
    if not split_done:
        hit_rows.append(f'<p class="agg good">全部 {hit_n} 块 / {hit_sz:,} 字都命中缓存</p>')

    out = ""
    if c["out"]:
        out = ('<h4 class="sec">本次输出 <small>不占输入上下文</small></h4>'
               + "".join(block({"k": o["kind"], "l": o["label"], "n": len(o["text"]), "t": o["text"]}, "none")
                          for o in c["out"]))
    return "".join(parts) + "".join(hit_rows) + "".join(miss_rows) + out


def render(ctx, calls, meta, turns, src, back="", trimmed=0):
    billed = [c for c in calls if c["pin"]]
    tin = sum(c["pin"] for c in billed)
    thit = sum(c["hit"] for c in billed)
    tout = sum(c["pout"] for c in calls)
    tcredit = sum(c.get("credit") or 0 for c in calls)
    rate = thit / tin if tin else 0
    title = meta.get("aiTitle") or os.path.basename(os.path.dirname(src))

    from collections import Counter
    sz = Counter()
    for b in ctx:
        sz[compose_cat(b)] += b["n"]
    total_sz = sum(sz.values()) or 1
    palette = {"tool_result": "#888780", "injected": "#EF9F27", "user": "#378ADD",
               "tool_call": "#B4B2A9", "assistant": "#1D9E75"}
    names = {"tool_result": "工具返回", "injected": "系统提示", "user": "用户输入",
             "tool_call": "工具参数", "assistant": "助手回复"}
    order = ["tool_result", "injected", "user", "tool_call", "assistant"]
    compose = "".join(f'<i style="width:{sz[k]/total_sz*100:.2f}%;background:{palette[k]}"></i>'
                      for k in order if sz[k])
    legend = "".join(f'<span><i style="background:{palette[k]}"></i>{names[k]} {sz[k]:,} 字</span>'
                     for k in order if sz[k])

    def call_html(c):
        r = (c["hit"] / c["pin"]) if c["pin"] else None
        cls = "aux" if r is None else ("bad" if r < 0.5 else ("warn" if r < 0.8 else ""))
        if r is None:
            bar = '<span class="bar empty"></span>'
            nums = '<span class="num in">并列调用 · 无独立 usage</span><span class="pct">—</span>'
        else:
            miss = c["pin"] - c["hit"]
            bar = (f'<span class="bar"><i class="hit" style="width:{r*100:.2f}%"></i>'
                   f'<i class="miss" style="width:{(1-r)*100:.2f}%"></i></span>')
            nums = (f'<span class="num in">输入 {c["pin"]:,}</span>'
                    f'<span class="num hit">命中 {c["hit"]:,}</span>'
                    f'<span class="num miss">未命中 {miss:,}</span>'
                    f'<span class="num out">输出 {c["pout"]:,}</span>'
                    + (f'<span class="num credit">{c.get("credit",0):.2f} 分</span>' if tcredit else "")
                    + f'<span class="pct">{r:.0%}</span>')
        return (f'<details class="call {cls}">'
                f'<summary><span class="idx">#{c["seq"]}</span>{bar}{nums}'
                f'<span class="tool">{html.escape(c["tool"])}</span></summary>'
                f'<div class="body">{body_html(ctx, c)}</div></details>')

    by_turn = {}
    for c in calls:
        by_turn.setdefault(c.get("turn", 0), []).append(c)

    rounds_html = []
    for t in turns:
        cs = by_turn.get(t["i"], [])
        pin = sum(c["pin"] for c in cs)
        pout = sum(c["pout"] for c in cs)
        cred = sum(c["credit"] for c in cs)
        hit = sum(c["hit"] for c in cs)
        rr = (hit / pin) if pin else 0
        first = next((c for c in cs if c["pin"]), None)
        cold = first is not None and (first["hit"] / first["pin"]) < 0.5
        rounds_html.append(f"""
<details class="turn">
  <summary>
    <span class="tno">轮 {t['i']}</span>
    <span class="tk tk-{t.get('kind', 'other')}">{USER_KIND_LABEL.get(t.get('kind', 'other'), '内部消息')}</span>
    <span class="tq">{html.escape(t.get('disp') or t['q'])}</span>
    <span class="tn">{t['n']} 次调用</span>
    {f'<span class="cold">缓存冷启动</span>' if cold else ''}
    <span class="num out">输出 {pout:,}</span>
    <span class="num credit">{cred:.2f} 分</span>
  </summary>
  <div class="tbody">
    <p class="tmeta">这一轮分 {t['n']} 次调用完成 · 输入 {pin:,} token（命中 {hit:,}，{rr:.0%}）· 输出 {pout:,} token · <b>积分 {cred:.2f}</b>
    {f'<br><span class="coldnote">首调缓存命中率 {first["hit"]/first["pin"]:.0%}（可能因会话切换或缓存过期触发全量重算，消耗 {first["credit"]:.2f} 积分）</span>' if cold else ''}
    {f'<br><span class="fine">含系统注入 {t["inj"]:,} 字</span>' if t.get("inj") else ''}</p>
    {''.join(call_html(c) for c in cs)}
  </div>
</details>""")
    if by_turn.get(0):
        rounds_html.insert(0, f"""
<details class="turn">
  <summary><span class="tno">开场</span><span class="tq">首条用户消息之前的调用</span>
    <span class="tn">{len(by_turn[0])} 次</span>
    <span class="num credit">{sum(c['credit'] for c in by_turn[0]):.2f} 分</span></summary>
  <div class="tbody">{''.join(call_html(c) for c in by_turn[0])}</div>
</details>""")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Token 轨迹 · {html.escape(title)}</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;padding:26px 30px 60px;font:14px/1.65 system-ui,-apple-system,"Noto Sans CJK SC",sans-serif;color:#2C2C2A;background:#fff}}
h1{{font-size:19px;font-weight:500;margin:0 0 4px}}
.back{{display:inline-block;font-size:12px;color:#378ADD;text-decoration:none;margin-bottom:10px}}
.back:hover{{text-decoration:underline}}
.sub{{color:#5F5E5A;font-size:12px;margin-bottom:20px}}
.trimnote{{background:#FAEEDA;border-left:2px solid #EF9F27;padding:9px 13px;border-radius:0 8px 8px 0;font-size:12px;color:#854F0B;margin-bottom:16px}}
.kpi{{display:flex;gap:9px;flex-wrap:wrap;margin-bottom:22px}}
.kpi div{{background:#F1EFE8;border-radius:10px;padding:11px 15px;min-width:126px}}
.kpi b{{display:block;font-size:19px;font-weight:500;line-height:1.3}}
.kpi span{{font-size:11px;color:#5F5E5A}}
h4.sec{{margin:16px 0 6px;font-size:12.5px;font-weight:500;color:#5F5E5A}}
h4.sec small{{font-weight:400;color:#B4B2A9;margin-left:6px}}
.compose{{display:flex;height:22px;border-radius:5px;overflow:hidden;background:#F1EFE8;margin-bottom:7px}}
.compose i{{display:block;height:100%}}
.legend{{font-size:11.5px;color:#5F5E5A;margin-bottom:18px;display:flex;gap:14px;flex-wrap:wrap}}
.legend span{{display:inline-flex;align-items:center;gap:5px}}
.legend i{{display:inline-block;width:9px;height:9px;border-radius:2px}}
.note{{background:#E6F1FB;border-left:2px solid #378ADD;padding:10px 14px;border-radius:0 8px 8px 0;font-size:12.5px;margin-bottom:18px;color:#0C447C}}
.flow{{font-size:12px;color:#5F5E5A;margin-bottom:12px}}
.call{{border:1px solid #E3E1D9;border-radius:8px;margin-bottom:5px;overflow:hidden;background:#fff;content-visibility:auto;contain-intrinsic-size:auto 40px}}
.turn{{border:1px solid #D3D1C7;border-radius:11px;margin-bottom:12px;background:#fff;content-visibility:auto;contain-intrinsic-size:auto 60px}}
.turn>summary{{display:flex;align-items:center;gap:10px;padding:11px 14px;cursor:pointer;list-style:none;flex-wrap:wrap}}
.turn>summary::-webkit-details-marker{{display:none}}
.tno{{background:#2C2C2A;color:#fff;font-size:11px;padding:1px 9px;border-radius:10px;white-space:nowrap}}
.tk{{font-size:10.5px;padding:1px 8px;border-radius:9px;white-space:nowrap;background:#F1EFE8;color:#5F5E5A}}
.tk-user{{background:#1D9E75;color:#fff;font-weight:600}}
.tk-task{{background:#FAEEDA;color:#854F0B}}
.tk-compact{{background:#EEEDFE;color:#534AB7}}
.tq{{flex:1;font-size:13px;color:#2C2C2A;min-width:170px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.tn{{font-size:11.5px;color:#5F5E5A;background:#F1EFE8;padding:1px 9px;border-radius:10px;white-space:nowrap}}
.cold{{font-size:11px;color:#A32D2D;background:#FCEBEB;padding:1px 9px;border-radius:10px;white-space:nowrap}}
.coldnote{{color:#A32D2D}}
.tbody{{padding:0 12px 11px;border-top:1px solid #EFEDE5}}
.tmeta{{font-size:11.5px;color:#5F5E5A;margin:10px 0;padding:8px 11px;background:#F7F6F2;border-radius:6px;line-height:1.7}}
.call[open]{{background:#FCFCFA}}
.call.warn{{border-color:#EF9F27}} .call.bad{{border-color:#E24B4A}}
.call.aux{{border-style:dashed;background:#FAFAF7}}
.call>summary{{display:flex;align-items:center;gap:9px;padding:7px 11px;cursor:pointer;list-style:none}}
.call>summary::-webkit-details-marker{{display:none}}
.idx{{color:#888780;font-size:12px;min-width:32px}}
.bar{{flex:1;height:13px;background:#F1EFE8;border-radius:3px;overflow:hidden;display:flex;min-width:90px}}
.bar i{{display:block;height:100%}}
.bar .hit{{background:#378ADD}} .bar .miss{{background:#EF9F27}}
.num{{font-size:11.5px;color:#5F5E5A;font-variant-numeric:tabular-nums;min-width:72px;text-align:right;white-space:nowrap}}
.num.hit{{color:#185FA5}} .num.miss{{color:#BA7517}} .num.out{{color:#0F6E56}}
.num.credit{{color:#854F0B;font-weight:500}}
.pct{{font-size:12px;font-weight:500;min-width:40px;text-align:right}}
.call.warn .pct{{color:#BA7517}} .call.bad .pct{{color:#A32D2D}}
.tool{{font-size:11px;color:#888780;min-width:84px;text-align:right}}
.body{{padding:2px 14px 14px;border-top:1px solid #EFEDE5}}
.tot{{font-size:11.5px;color:#5F5E5A;margin:8px 0;padding:7px 11px;background:#F1EFE8;border-radius:6px}}
.fine{{color:#888780;font-size:11px}}
.agg{{font-size:11.5px;color:#888780;margin:6px 0;padding:5px 11px;background:#F7F6F2;border-radius:5px}}
.agg.good{{color:#185FA5;background:#E6F1FB66}}
.split{{display:flex;align-items:center;gap:8px;font-size:11px;color:#BA7517;margin:9px 0}}
.split:before,.split:after{{content:"";flex:1;height:1px;background:#EF9F27;opacity:.5}}
.blk{{border-left:3px solid #D3D1C7;margin-bottom:4px;border-radius:0 5px 5px 0;background:#fff}}
.blk>summary{{display:flex;flex-direction:column;align-items:flex-start;gap:3px;padding:6px 11px;cursor:pointer;list-style:none;font-size:11.5px;color:#888780}}
.blk>summary::-webkit-details-marker{{display:none}}
.blk>summary b{{font-weight:500;color:#444441;font-size:12px}}
.hd1{{display:flex;align-items:center;gap:8px;width:100%;flex-wrap:wrap}}
.cmd{{display:block;font:11px/1.5 ui-monospace,"Noto Sans Mono CJK SC",monospace;color:#185FA5;word-break:break-all;width:100%;text-align:left}}
.blk .sz{{font-variant-numeric:tabular-nums}}
.blk .hint2{{margin-left:auto;color:#378ADD;font-size:11px}}
.blk pre{{margin:0;padding:2px 12px 10px;font:12px/1.6 ui-monospace,"Noto Sans Mono CJK SC",monospace;white-space:pre-wrap;word-break:break-word;max-height:320px;overflow:auto}}
.blk.hit{{border-left-color:#378ADD;background:#E6F1FB22}}
.blk.miss{{border-left-color:#EF9F27;background:#FAEEDA44}}
.blk.part{{border-left-color:#7F77DD;background:#EEEDFE44}}
.blk.none{{border-left-color:#D3D1C7}}
.blk.one{{display:flex;align-items:center;gap:8px;padding:5px 11px;font-size:11.5px;color:#888780;border-left-width:3px;border-left-style:solid;background:#FAFAF8}}
.blk.one b{{font-weight:500;color:#5F5E5A;font-size:12px}}
.blk.user{{border-left-color:#378ADD}} .blk.assistant{{border-left-color:#1D9E75}}
.blk.injected{{border-left-color:#EF9F27}} .blk.reasoning{{border-left-color:#B4B2A9}}
.blk.tool_result{{border-left-color:#888780}} .blk.tool_call{{border-left-color:#B4B2A9}}
.chip{{display:inline-block;font-size:10.5px;padding:0 6px;border-radius:9px;line-height:16px;font-style:normal}}
.chip.hit{{background:#E6F1FB;color:#185FA5}} .chip.miss{{background:#FAEEDA;color:#BA7517}}
.chip.part{{background:#EEEDFE;color:#534AB7}} .chip.none{{background:#F1EFE8;color:#888780}}
.none{{color:#B4B2A9;font-size:12px;margin:6px 0}}
.refrow{{display:flex;flex-direction:column;align-items:flex-start;gap:3px;padding:5px 11px;font-size:11.5px;color:#888780;background:#FAFAF8;margin-bottom:4px;border-radius:0 5px 5px 0;border-left:3px solid #EF9F27}}
.refrow.part{{border-left-color:#7F77DD}} .refrow.none{{border-left-color:#D3D1C7}}
.refrow a{{color:#185FA5;text-decoration:none;font-weight:500;font-size:12px}}
.refrow a:hover{{text-decoration:underline}}
.refrow .sz{{font-variant-numeric:tabular-nums}}
.refrow .hint2{{margin-left:auto;color:#B4B2A9;font-size:11px}}
h2.dicth{{font-size:15px;font-weight:500;margin:34px 0 4px;padding-top:18px;border-top:1px solid #E3E1D9}}
.dictsub{{font-size:12px;color:#5F5E5A;margin-bottom:14px}}
.dict{{border-left:3px solid #D3D1C7;margin-bottom:4px;background:#fff;border-radius:0 5px 5px 0;scroll-margin-top:14px}}
.dict .dh{{display:flex;gap:8px;align-items:center;padding:6px 11px;font-size:11.5px;color:#888780;flex-wrap:wrap}}
.dict .dg{{color:#378ADD;min-width:44px;text-decoration:none;font-variant-numeric:tabular-nums;cursor:pointer}}
.dict .dg:hover{{text-decoration:underline;color:#0C447C}}
.dict .dh b{{font-weight:500;color:#444441;font-size:12px}}
.dict .cmd{{padding:0 11px 5px}}
.dict .totop{{margin-left:auto;color:#B4B2A9;font-size:11px;text-decoration:none}}
.dict pre{{display:none;margin:0;padding:2px 12px 12px;font:12px/1.6 ui-monospace,"Noto Sans Mono CJK SC",monospace;white-space:pre-wrap;word-break:break-word;max-height:420px;overflow:auto}}
.dict:target{{border-left-color:#378ADD;background:#E6F1FB1a}}
.dict:target pre{{display:block}}
.dict:target .dh b{{color:#185FA5}}
.dict.user{{border-left-color:#378ADD}} .dict.assistant{{border-left-color:#1D9E75}}
.dict.injected{{border-left-color:#EF9F27}} .dict.tool_result{{border-left-color:#888780}}
.dict.tool_call{{border-left-color:#B4B2A9}}
</style>
<a id="top"></a>
{f'<a class="back" href="{back}">← 返回索引</a>' if back else ''}
<h1>Token 轨迹 · {html.escape(title)}</h1>
<div class="sub">{html.escape(os.path.basename(src))} · {len(calls)} 次模型调用 · 模型 {html.escape(billed[0]['model'] if billed else '?')}</div>
{f'<div class="trimnote">这个会话共 {len(calls)+trimmed} 次调用，页面只渲染最近 {len(calls)} 次（更早的 {trimmed} 次已省略，避免单页过大打不开）。</div>' if trimmed else ''}
{f'<div class="trimnote">源文件有 {meta.get("_skipped_lines", 0)} 行无法解析（多半是写入中途被读到），已跳过；下方统计不含这些行。</div>' if meta.get("_skipped_lines") else ''}

<div class="kpi">
  <div><b>{len(turns)}</b><span>对话轮次</span></div>
  <div><b>{tin:,}</b><span>累计输入 token</span></div>
  <div><b>{thit:,}</b><span>其中命中缓存</span></div>
  <div><b>{tin-thit:,}</b><span>未命中（真计费）</span></div>
  <div><b>{tout:,}</b><span>累计输出 token</span></div>
  <div><b>{rate:.1%}</b><span>缓存命中率</span></div>
  {f'<div><b>{tcredit:.1f}</b><span>累计积分（{tcredit/max(1,len(billed)):.3f}/次）</span></div>' if tcredit else ''}
</div>

<h4 class="sec">上下文字符构成 <small>按原始字符数统计</small></h4>
<div class="compose">{compose}</div>
<div class="legend">{legend}</div>

<div class="note">
点击调用展开上下文明细，黄线以上为缓存命中区，以下为未命中区；点击具体块可查看原文（缓存边界按字符占比估算）。<br>
每条末尾的「x.xx 分」是接口回传的 <code>credit</code> 逐次累加；本机实测单价约 0.014 积分/万 token（已含缓存折扣），
<b>积分差异基本等于用量差异</b>，不是单价变了。
</div>

{''.join(rounds_html)}

<h2 class="dicth" id="dict">上下文块字典 <a href="#top" style="font-size:11px;color:#B4B2A9;font-weight:400;text-decoration:none">↑ 顶部</a></h2>
<div class="dictsub">这里每个块只存一份，点上面调用里的「跳到块字典」会定位到对应块并自动展开原文。
共 {len(ctx)} 块。</div>
{dict_html(ctx)}
</html>
"""


_SCAN_FILES = {}          # path -> ((mtime_ns, size), stats)
_LIGHT_FILES = {}         # 仅在两次轻索引之间复用，绝不充当深索引或写入磁盘
_SCAN_LAST = {"sig": None, "out": None}
# 主进程持有的外部源全量缓存（含 digest / rows_b / rows_c / uses）。
# 进程池子进程不会写主进程的 bridge._CACHE，如果不在这里按 bridge._sig() 缓存，
# 60s TTL 刷新或单文件追加时会走 _external_summaries() 退回串行扫描且把所有外部源的
# digest / rows 全部丢掉。
_EXT_DEEP_CACHE = {"sig": None, "non_cx_sig": None, "no_rows": None, "out": None}
# 外部源逐文件 / 逐源 / 逐会话增量缓存：
# 当本机有活跃 Codex / Antigravity / DSH 会话持续追加写入时，60 s TTL 到期后
# 不再整包作废重扫全部 1,000+ 历史文件与 400+ 会话摘要，而是只重扫变更的那一两个文件。
_EXT_CODEX_FILES = {}   # path -> ((mtime_ns, size), parsed_dict)
_EXT_CODEX_PENDING = set()  # 轻索引已解析、待全量阶段写入 SQLite 的路径
_EXT_CODEX_MERGED = {}  # root_sid -> (group_sig, [main_summ, *sub_summs])
_EXT_AGY_FILES = {}     # path -> (agy_sig, summary_dict)
_EXT_DSH_FILES = {}     # path -> ((mtime_ns, size), summary_dict)
_EXT_SRC_CACHE = {}     # "zcode" -> (src_sig_tuple, [summary_dict, ...])
_EXT_DIGEST_CACHE = {}  # sid -> (digest_key, digest, rows, bloom, grams)
_WB_META_CACHE = {"key": None, "meta": {}, "meta_ok": False, "meta_sig": ()}


class SessionIndex(list):
    def __init__(self, stats, meta, meta_ok, file_sig=None):
        super().__init__(summarize_sessions(stats, meta, meta_ok))
        self.stats = stats
        self.meta = meta
        self.meta_ok = meta_ok
        # sid -> (mtime_ns, size)。检索缓存靠它判断「哪些会话在这期间变了」，
        # 只重扫变化的那几个，不必因为别的会话追加一行就整库重扫。
        # 外部源的 _rev 来自各自的文件组或数据库版本。
        self.file_sig = file_sig or {}
        for item in self:
            if item["id"] in self.file_sig:
                item["_rev"] = self.file_sig[item["id"]]

    def without(self, ids):
        # 隐私会话也不能参与公开索引的模型名投票。
        return SessionIndex([s for s in self.stats if s["id"] not in ids],
                            self.meta, self.meta_ok, self.file_sig)


class _BlockRef(object):
    """列式块表的轻量单行视图（48 B，兼容 dict 下标与 .get()）。"""
    __slots__ = ("_t", "_i")

    def __init__(self, table, idx):
        self._t = table
        self._i = idx

    def __getitem__(self, key):
        t, i = self._t, self._i
        if key == "k":
            return t.k[i]
        if key == "l":
            return t.l[i]
        if key == "c":
            return t.c[i]
        if key == "p":
            return t.p[i]
        if key == "n":
            return t.n[i]
        if key == "e":
            return t.e[i]
        if key == "ts":
            return t.ts[i]
        raise KeyError(key)

    def get(self, key, default=None):
        t, i = self._t, self._i
        if key == "k":
            return t.k[i]
        if key == "l":
            return t.l[i]
        if key == "c":
            return t.c[i]
        if key == "p":
            return t.p[i]
        if key == "n":
            return t.n[i]
        if key == "e":
            return t.e[i]
        if key == "ts":
            return t.ts[i]
        return default


class BlockRows(object):
    """列式紧凑块行表：array('I'/'q') + intern 字符串元组，常驻比逐行 dict 省 ~90%。"""
    __slots__ = ("k", "l", "c", "p", "n", "e", "ts")

    def __init__(self, k, l, c, p, n, e, ts):
        self.k = k
        self.l = l
        self.c = c
        self.p = p
        self.n = n
        self.e = e
        self.ts = ts

    def __len__(self):
        return len(self.n)

    def __getitem__(self, idx):
        return _BlockRef(self, idx)

    def __iter__(self):
        for i in range(len(self.n)):
            yield _BlockRef(self, i)

    def __getstate__(self):
        return (self.k, self.l, self.c, self.p, self.n, self.e, self.ts)

    def __setstate__(self, st):
        intern = sys.intern
        k, l, c, p, n, e, ts = st
        self.k = tuple(intern(x) for x in k)
        self.l = tuple(intern(x) for x in l)
        self.c = c
        self.p = tuple(intern(x) if x else "" for x in p)
        self.n = n
        self.e = e
        self.ts = ts


class _CallRef(object):
    """列式调用表的轻量单行视图（48 B，兼容 dict 下标与 .get()）。"""
    __slots__ = ("_t", "_i")

    def __init__(self, table, idx):
        self._t = table
        self._i = idx

    def __getitem__(self, key):
        t, i = self._t, self._i
        if key == "pin":
            return t.pin[i]
        if key == "pout":
            return t.pout[i]
        if key == "hit":
            return t.hit[i]
        if key == "seq":
            return t.seq[i]
        if key == "ts":
            return t.ts[i]
        if key == "model":
            return t.model[i]
        if key == "tool":
            return t.tool[i]
        if key == "credit":
            return t.credit[i]
        if key == "turn":
            return t.turn[i]
        if key == "cost":
            return t.cost[i]
        raise KeyError(key)

    def get(self, key, default=None):
        t, i = self._t, self._i
        if key == "pin":
            return t.pin[i]
        if key == "pout":
            return t.pout[i]
        if key == "hit":
            return t.hit[i]
        if key == "seq":
            return t.seq[i]
        if key == "ts":
            return t.ts[i]
        if key == "model":
            return t.model[i]
        if key == "tool":
            return t.tool[i]
        if key == "credit":
            return t.credit[i]
        if key == "turn":
            return t.turn[i]
        if key == "cost":
            return t.cost[i]
        return default


class CallRows(object):
    """列式紧凑调用行表：array('I'/'q'/'d') + intern 字符串元组，常驻比逐行 dict 省 ~90%。

    cost 是扫描期逐调用预计算的刊例价（CNY，未计价为 0.0），供 /tools、宽表、
    聚合接口直接读取，避免每次请求对同一批调用重复查定价表（实测 4.4 万次 ~83 ms）。
    """
    __slots__ = ("seq", "pin", "hit", "pout", "ts", "model", "tool", "credit", "turn", "cost")

    def __init__(self, seq, pin, hit, pout, ts, model, tool, credit, turn, cost):
        self.seq = seq
        self.pin = pin
        self.hit = hit
        self.pout = pout
        self.ts = ts
        self.model = model
        self.tool = tool
        self.credit = credit
        self.turn = turn
        self.cost = cost

    def __len__(self):
        return len(self.seq)

    def __getitem__(self, idx):
        return _CallRef(self, idx)

    def __iter__(self):
        for i in range(len(self.seq)):
            yield _CallRef(self, i)

    def __getstate__(self):
        return (self.seq, self.pin, self.hit, self.pout, self.ts,
                self.model, self.tool, self.credit, self.turn, self.cost)

    def __setstate__(self, st):
        intern = sys.intern
        if len(st) == 10:
            seq, pin, hit, pout, ts, model, tool, credit, turn, cost = st
        else:
            seq, pin, hit, pout, ts, model, tool, credit, turn = st
            from array import array
            cost_fn = pricing.cost_cny
            cost = array("d", (cost_fn(model[i], pin[i], hit[i], pout[i], ts[i]) or 0.0
                               for i in range(len(seq))))
        self.seq = seq
        self.pin = pin
        self.hit = hit
        self.pout = pout
        self.ts = ts
        self.model = tuple(intern(x) if x else "" for x in model)
        self.tool = tuple(intern(x) if x else "" for x in tool)
        self.credit = credit
        self.turn = turn
        self.cost = cost


def session_rows(ctx, calls, uses=None, call_costs=None):
    """把一次解析压成 /rank /tools /api/analytics 用的列式紧凑行数据。

    旧版为每个块/调用建 Python dict（11.5 万行常驻约 90 MB，且跨进程 pickle 重）。
    改为 BlockRows / CallRows 列式 array + sys.intern 字符串后，常驻压到 ~10 MB，
    跨进程 IPC 体积同步缩减一个量级。
    """
    from array import array
    intern = sys.intern
    if uses is None:
        uses = _block_uses(calls, len(ctx))
    bk, bl, bc, bp = [], [], [], []
    bn, be, bts = array("I"), array("I"), array("q")
    for b in ctx:
        k = b["k"]
        l = b["l"]
        c = b.get("c") or ""
        p = b.get("p") or (prog_of(c) if (
            k == "tool_result" and c and events.is_shell(l)) else "")
        bk.append(intern(k))
        bl.append(intern(l))
        bc.append(c)
        bp.append(intern(p) if p else "")
        nv = b["n"]
        ev = b.get("e") or 0
        bn.append(nv if nv > 0 else 0)
        be.append(ev if ev > 0 else 0)
        bts.append(int(b.get("ts") or 0))
    cseq, cturn = array("I"), array("I")
    cpin, chit, cpout, cts = array("q"), array("q"), array("q"), array("q")
    ccr = array("d")
    reuse_costs = call_costs is not None and len(call_costs) == len(calls)
    ccost = array("d", call_costs) if reuse_costs else array("d")
    cmod, ctool = [], []
    cost_fn = pricing.cost_cny
    for c in calls:
        sq = c["seq"]
        tn = c.get("turn") or 0
        pin_v = int(c["pin"] or 0)
        hit_v = int(c["hit"] or 0)
        pout_v = int(c["pout"] or 0)
        cseq.append(sq if sq > 0 else 0)
        cpin.append(pin_v)
        chit.append(hit_v)
        cpout.append(pout_v)
        ts_v = int(c.get("ts") or 0)
        cts.append(ts_v)
        m = c.get("model") or ""
        tl = c.get("tool") or ""
        cmod.append(intern(m) if m else "")
        ctool.append(intern(tl) if tl else "")
        ccr.append(float(c.get("credit") or 0.0))
        if not reuse_costs:
            ccost.append(cost_fn(m, pin_v, hit_v, pout_v, ts_v) or 0.0)
        cturn.append(tn if tn > 0 else 0)
    return (BlockRows(tuple(bk), tuple(bl), tuple(bc), tuple(bp), bn, be, bts),
            CallRows(cseq, cpin, chit, cpout, cts, tuple(cmod), tuple(ctool), ccr, cturn, ccost),
            array("I", (u if u > 0 else 0 for u in uses)))


def scan_file(f):
    """读一个会话 jsonl，返回索引摘要 + 全库统计摘要 + 16 KiB Bloom 过滤器。

    走 build(lean=True, scan=True)：一次遍历同时产出「索引要的字段」与「统计要的
    块 / 调用信息」，正文留空（lean），所以峰值内存只有几十 KB/会话。
    原先这里是独立的一遍轻量扫描（只解 rawUsage 那几行），和预热里的 build 各跑
    一遍全量 json.loads —— 本机 11.0 s + 21.8 s，合并后只跑一遍。
    """
    # 默认冷启动不在 deep 主路径里为 540 MB 本地 JSONL 构 Bloom（避免拖慢 deep 与 /stats）：
    # 本地 Bloom 改由 deep 就绪后从页缓存原始字节零 json.loads 补齐为 scope='all'，
    # 供 search(scope='all') 与倒排索引直接剪枝，避免在 scan_file 里重复构 blocks 级 Bloom。
    ctx, calls, meta, turns = build(f, full=True, lean=True, scan=True, bloom=None)
    s = meta["_scan"]
    s["path"] = f
    s["id"] = os.path.basename(f)[:-6]
    uses = _block_uses(calls, len(ctx))
    # ws / 标题由调用方从 db 补齐，这里先留空（见 scan_all）
    no_rows = bool(os.environ.get("TRACE_NO_ROWS"))
    call_costs = None if no_rows else []
    s["digest"] = session_summary(ctx, calls, meta, turns, s["id"], "",
                                  uses=uses, call_costs=call_costs)
    if not no_rows:
        # /rank 的块行 / 调用行。关掉可省约 40 MB 常驻，代价是那三个页面
        # 退回全库现解析（本机 20 s 级）。只在扫描 worker 里算，不必回主进程重算。
        s["rows_b"], s["rows_c"], s["uses"] = session_rows(
            ctx, calls, uses=uses, call_costs=call_costs)
    return s


def session_cost(s):
    """会话级刊例价估算的退化路径：按各模型输入 token 占比分摊 hit/pout。

    正常情况下会话摘要里的 cost 是逐调用 `cost_cny` 汇总（与 /api/stats 同口径）；
    只有浅索引 / 外部源预热前拿不到摘要时才用这里兜底。没有逐调用模型明细时，
    按输入 token 占比是最接近真值的做法——同一会话通常只有 1~2 个模型。
    """
    models = s.get("models") or {}
    total = sum(models.values())
    if not total:
        return 0.0
    hit, pout = s.get("hit") or 0, s.get("pout") or 0
    cost = 0.0
    for m, pin in models.items():
        share = pin / total
        c = pricing.cost_cny(m, pin, int(hit * share), int(pout * share))
        cost += c or 0.0
    return cost


def _scan_existing(path):
    """扫一个会话；单个坏文件不该让整轮索引扫描失败（下次刷新会重试它）。

    原先只捕 FileNotFoundError。现在 scan_file 还要建块元数据，坏行 / 编码问题
    导致的异常概率更高，所以统一降级为「这个会话先不进索引」。
    """
    try:
        return scan_file(path)
    except FileNotFoundError:
        return None  # 枚举后会话被清理，下次刷新会重新枚举。
    except Exception as e:
        print("token-trace: 跳过无法解析的会话 %s（%s: %s）"
              % (os.path.basename(path), type(e).__name__, e), file=sys.stderr)
        return None


def _external_summaries(force):
    try:
        from sources import bridge
        return bridge.scan_external(force=force)
    except Exception as e:
        print("token-trace: 外部源跳过（%s: %s）" % (type(e).__name__, e), file=sys.stderr)
        return []


def _scan_one_source(name):
    """子进程：只扫一个外部平台，失败返回 None（防止空结果污染缓存）。"""
    try:
        from sources import bridge
        return bridge.scan_source(name)
    except Exception as e:
        print("token-trace: %s 源跳过（%s: %s）" % (name, type(e).__name__, e),
              file=sys.stderr)
        return None


def _scan_ext_file(job):
    """子进程：外部源的单文件解析（目前只有 codex 拆到文件级）。"""
    name, path = job
    try:
        from sources import bridge
        return bridge.scan_one_file(name, path)
    except Exception:
        return path, None


# 可选性能开关：默认 False（保留 codex-subagent 深索引与默认跨会话检索）；
# 开启后同步 _TT_SKIP_SUBAGENTS 供 Windows spawn 子进程继承。
SKIP_SUBAGENTS = False


def set_skip_subagents(enabled):
    global SKIP_SUBAGENTS
    SKIP_SUBAGENTS = bool(enabled)
    if SKIP_SUBAGENTS:
        os.environ["_TT_SKIP_SUBAGENTS"] = "1"
    else:
        os.environ.pop("_TT_SKIP_SUBAGENTS", None)


def skip_codex_deep(s):
    """该 Codex 会话是否跳过后台 deep 摘要/Bloom 与默认跨会话检索。"""
    agent = s.get("agent")
    return agent == "codex-guardian" or (SKIP_SUBAGENTS and agent == "codex-subagent")


_EXT_SOURCES = ("codex", "zcode", "dsh", "antigravity", "opencode")
_WHOLE_EXT_SOURCES = ("zcode", "opencode")


def _cpu_workers():
    """跨平台可用 CPU 核数（Linux 读亲和性集合，Windows / macOS 用 cpu_count）。"""
    if hasattr(os, "sched_getaffinity"):
        try:
            n = len(os.sched_getaffinity(0))
            if n > 0:
                return n
        except OSError:
            pass
    return os.cpu_count() or 1


def _can_spawn_pool():
    """当前运行环境是否可安全启用 spawn 进程池（兼容 Linux / macOS / Windows 及单文件 bat）。"""
    if os.environ.get("TRACE_NO_PARALLEL"):
        return False
    # 兼容老版 TokenTrace.bat：旧版 launcher.py 装了 _MemFinder 但缺少 __main__ 保护，
    # 若直接 spawn 会递归拉起服务；新版 launcher.py 会设 sys._tt_bundle_mp_safe = True。
    if any(type(f).__name__ == "_MemFinder" for f in sys.meta_path):
        if not getattr(sys, "_tt_bundle_mp_safe", False):
            return False
    main_mod = sys.modules.get("__main__")
    main_file = getattr(main_mod, "__file__", None)
    if main_file and not os.path.isfile(main_file):
        return False
    return True


def _scan_ext_chunk(jobs):
    """子进程：批量解析多个小外部源文件，减少 Windows 管道 IPC 往返。"""
    return [_scan_ext_file(job) for job in jobs]


def _peek_codex_sid(path):
    """子进程任务：快速读取单个 Codex rollout 的 session_meta.session_id。"""
    from sources import codex as _cx_mod
    return path, _cx_mod.peek_sid(path)


def _peek_codex_deep_key(path):
    """子进程任务：读取 Codex rollout 的 deep 归属键（Guardian 返回 None，跳过单遍 deep）。"""
    from sources import codex as _cx_mod
    return path, _cx_mod.peek_deep_key(path)


_MP_CTX_LOCK = threading.Lock()
_FORKSERVER_PRELOADED = False
_FORKSERVER_MODULES = (
    "gen_trace", "pricing", "core.bloom", "sources.bridge",
    "sources.codex", "sources.antigravity", "sources.dsh",
    "sources.zcode", "sources.opencode", "sources._zstd",
)
_SHUTDOWN_EV = threading.Event()
_ACTIVE_POOLS = set()
_ACTIVE_POOLS_LOCK = threading.Lock()


def clear_shutdown():
    """重置服务关闭标志（供 main 启动或单测复用进程时调用）。"""
    _SHUTDOWN_EV.clear()


def is_shutting_down():
    """当前服务是否正在退出。"""
    return _SHUTDOWN_EV.is_set()


def _terminate_pool(pool):
    # 仅终止 worker 子进程，不从外部线程调 pool.shutdown(wait=False)：
    # Python 3.8 上外部 shutdown 会提前关闭 QueueManagerThread 的 wakeup 句柄，
    # 导致 owning 线程的 f.result() 永久挂起；终止进程后 QueueManagerThread 会自行
    # 标记 BrokenProcessPool 唤醒调用方，再由 owning 线程的 __exit__ 收尾。
    procs = getattr(pool, "_processes", None)
    if isinstance(procs, dict):
        for proc in list(procs.values()):
            try:
                if proc.is_alive():
                    proc.terminate()
            except Exception:
                pass


def request_shutdown():
    """标记退出并立即终止仍在运行的扫描进程池，防止后台守护线程遗留孤儿 worker。"""
    _SHUTDOWN_EV.set()
    with _ACTIVE_POOLS_LOCK:
        pools = list(_ACTIVE_POOLS)
        _ACTIVE_POOLS.clear()
    for pool in pools:
        _terminate_pool(pool)


class _TrackedPool(object):
    """登记在途 ProcessPoolExecutor；退出时由 request_shutdown() 主动终止 worker。"""

    def __init__(self, workers, mp_ctx):
        self._workers = workers
        self._mp_ctx = mp_ctx
        self.pool = None

    def __enter__(self):
        from concurrent.futures import ProcessPoolExecutor
        self.pool = ProcessPoolExecutor(self._workers, mp_context=self._mp_ctx)
        with _ACTIVE_POOLS_LOCK:
            _ACTIVE_POOLS.add(self.pool)
        if _SHUTDOWN_EV.is_set():
            _terminate_pool(self.pool)
        return self.pool

    def __exit__(self, exc_type, exc, tb):
        with _ACTIVE_POOLS_LOCK:
            _ACTIVE_POOLS.discard(self.pool)
        try:
            self.pool.shutdown(wait=True)
        except Exception:
            pass
        return exc_type is not None and _SHUTDOWN_EV.is_set()


def _mp_ctx():
    """选择安全的低开销进程上下文：Linux 单线程用 fork，多线程用预加载 forkserver，其余用 spawn。"""
    import multiprocessing
    if sys.platform.startswith("linux") and not os.environ.get("TRACE_FORCE_SPAWN"):
        if threading.active_count() == 1:
            try:
                return multiprocessing.get_context("fork")
            except ValueError:
                pass
        try:
            ctx = multiprocessing.get_context("forkserver")
            global _FORKSERVER_PRELOADED
            with _MP_CTX_LOCK:
                if not _FORKSERVER_PRELOADED:
                    try:
                        ctx.set_forkserver_preload(list(_FORKSERVER_MODULES))
                    except Exception:
                        pass
                    _FORKSERVER_PRELOADED = True
            return ctx
        except (ValueError, RuntimeError, OSError):
            pass
    return multiprocessing.get_context("spawn")


def _scan_codex_deep_file(job):
    """子进程：单遍解析单个 Codex rollout，同时产出 merge 摘要与 digest/rows/bloom。

    旧流程先跑一遍 parse(keep_ctx=False) 再对胜出分片重新打开/解压并跑一遍
    _ext_digest_worker()；合并为单遍后消除第二次 I/O、zstd 解压与 JSON 解码。
    """
    path, no_rows, keep_g = job
    try:
        from sources import bridge, codex
        bb = BloomBuilder(keep_grams=keep_g)
        r = codex.parse(path, keep_ctx=True, tokens=True, lean=True, bloom=bb)
        calls_raw = r["calls"]
        cs_d = []
        for i, c in enumerate(calls_raw):
            dc = dict(c)
            dc.setdefault("seq", i + 1)
            dc.setdefault("out", [])
            dc.setdefault("vf", 0)
            dc.setdefault("credit", 0)
            dc.setdefault("src", "codex")
            cs_d.append(dc)
        meta_d = {
            "aiTitle": r["title"],
            "_compactions": r["meta"].get("_compactions", []),
            "_skipped_lines": r["bad"],
        }
        for key in ("_turn_events", "_turn_messages", "_turn_other_thread"):
            if key in r["meta"]:
                meta_d[key] = r["meta"][key]
        ctx_d, calls_d, meta_d, turns_d = bridge._turn_objects(r["ctx"], cs_d, meta_d)
        events.link_tools(ctx_d)
        for b in ctx_d:
            if b["t"]:
                b["t"] = ""
            if b.get("c"):
                if (not b.get("p") and b["k"] == "tool_result"
                        and events.is_shell(b["l"])):
                    b["p"] = prog_of(b["c"])
                b["c"] = b["c"][:120]
        uses = _block_uses(calls_d, len(ctx_d))
        sid = "codex-" + r["sid"]
        ws = r["cwd"] or "(未知工作区)"
        call_costs = None if no_rows else []
        dig = session_summary(ctx_d, calls_d, meta_d, turns_d, sid, ws,
                              uses=uses, call_costs=call_costs)
        rows = None if no_rows else session_rows(
            ctx_d, calls_d, uses=uses, call_costs=call_costs)
        blm = bb.finish()
        grams = bb.grams_u32() if keep_g else None
        r_slim = {
            "meta": r["meta"], "model": r["model"], "ctx": [],
            "calls": calls_raw, "sid": r["sid"], "cwd": r["cwd"],
            "title": r["title"], "bad": r["bad"],
        }
        return path, r_slim, (dig, rows, blm, grams)
    except Exception:
        return path, None, None


def _scan_light_chunk(paths):
    """子进程：批量轻量扫描多个小本地文件，减少 IPC 往返。"""
    return [_scan_light_file(p) for p in paths]


def _agy_batches(sizes):
    """大库单独派发，小库合并以减少 IPC。返回顺序不参与最终索引排序。"""
    small = []
    for path in sorted(sizes, key=sizes.get, reverse=True):
        if sizes[path] >= 1024 * 1024:
            yield [("antigravity", path)]
        else:
            small.append(("antigravity", path))
    for i in range(0, len(small), 4):
        yield small[i:i + 4]


def _scan_agy_deep_file(job):
    """子进程：单遍解析单个 Antigravity 会话库，同时产出摘要与 digest/rows/bloom。"""
    path, no_rows, keep_g = job
    try:
        from sources import antigravity, bridge
        signature = antigravity.session_signature(path)
        if signature[0] is None:
            return path, None, None
        bb = BloomBuilder(keep_grams=keep_g)
        r = antigravity.parse(path, keep_ctx=True, tokens=True, lean=True, bloom=bb)
        mt = max(st[0] for st in signature if st is not None) / 1e9
        summ = antigravity._summary(path, r, mt)
        cs = r["calls"]
        meta_d = {"aiTitle": r["title"], "_compactions": r.get("compactions", []),
                  "_skipped_lines": r["bad"]}
        blocked = [i for i, b in enumerate(r["ctx"]) if b.pop("_wait_unsafe", False)]
        if blocked:
            meta_d["_wait_blocked"] = blocked
        ctx_d, calls_d, meta_d, turns_d = bridge._turn_objects(r["ctx"], cs, meta_d)
        events.link_tools(ctx_d)
        for t in turns_d:
            if t.get("q"):
                bb.add(t["q"])
        for b in ctx_d:
            if b["t"]:
                b["t"] = ""
            if b.get("c"):
                if (not b.get("p") and b["k"] == "tool_result"
                        and events.is_shell(b["l"])):
                    b["p"] = prog_of(b["c"])
                b["c"] = b["c"][:120]
        uses = _block_uses(calls_d, len(ctx_d))
        call_costs = None if no_rows else []
        dig = session_summary(ctx_d, calls_d, meta_d, turns_d,
                              summ["id"], summ.get("ws") or "",
                              uses=uses, call_costs=call_costs)
        rows = None if no_rows else session_rows(
            ctx_d, calls_d, uses=uses, call_costs=call_costs)
        blm = bb.finish()
        grams = bb.grams_u32() if keep_g else None
        return path, summ, (dig, rows, blm, grams)
    except Exception:
        return path, None, None


def _scan_dsh_deep_file(job):
    """子进程：单遍解析单个 DSH 会话文件，同时产出摘要与 digest/rows/bloom（消除二次 zstd 解压）。"""
    path, no_rows, keep_g = job
    try:
        from sources import bridge, dsh
        st = os.stat(path)
        bb = BloomBuilder(keep_grams=keep_g)
        r = dsh.parse(path, keep_ctx=True, tokens=True, lean=True, bloom=bb)
        summ = dsh._summary(path, r, st.st_mtime)
        cs = [dict(c, seq=i + 1, src="dsh") for i, c in enumerate(r["calls"])]
        meta_d = {"aiTitle": r["title"], "_compactions": r["meta"].get("_compactions", []),
                  "_skipped_lines": r["bad"]}
        if "_turn_events" in r["meta"]:
            meta_d["_turn_events"] = r["meta"]["_turn_events"]
        ctx_d, calls_d, meta_d, turns_d = bridge._turn_objects(r["ctx"], cs, meta_d)
        events.link_tools(ctx_d)
        for b in ctx_d:
            if b["t"]:
                bb.add(b["t"])
                b["t"] = ""
            if b.get("c"):
                if (not b.get("p") and b["k"] == "tool_result"
                        and events.is_shell(b["l"])):
                    b["p"] = prog_of(b["c"])
                b["c"] = b["c"][:120]
        for t in turns_d:
            if t.get("q"):
                bb.add(t["q"])
        uses = _block_uses(calls_d, len(ctx_d))
        call_costs = None if no_rows else []
        dig = session_summary(ctx_d, calls_d, meta_d, turns_d,
                              summ["id"], summ.get("ws") or "",
                              uses=uses, call_costs=call_costs)
        rows = None if no_rows else session_rows(
            ctx_d, calls_d, uses=uses, call_costs=call_costs)
        blm = bb.finish()
        grams = bb.grams_u32() if keep_g else None
        return path, summ, (dig, rows, blm, grams)
    except Exception:
        return path, None, None


def _ext_digest_worker(s):
    """子进程：给一个外部源会话算 /stats 摘要 + /rank 行 + 16 KiB Bloom，返回 (sid, digest, rows, bloom)。

    外部源（Codex / AGY / ZCode）没有「索引扫描」这一步，摘要只能靠完整解析。
    放在索引扫描的同一个进程池里跑，启动时一次做完，后台就不必再有一个
    「外部源预热」跟在后面（实测那一段 13.4 s，且期间打开 /stats 要等它）。
    失败返回 (sid, None, None, None)：单个坏会话只让它自己缺摘要，不影响整轮索引。
    """
    sid = s.get("id") or ""
    try:
        keep_g = bool(os.environ.get("_TT_CACHE_GRAMS"))
        no_rows = bool(os.environ.get("TRACE_NO_ROWS"))
        bb = BloomBuilder(keep_grams=keep_g)
        ctx, calls, meta, turns = build(
            s.get("path") or "", full=True, lean=True, file_hint=s.get("file"), bloom=bb)
        uses = _block_uses(calls, len(ctx))
        call_costs = None if no_rows else []
        dig = session_summary(ctx, calls, meta, turns, sid, s.get("ws") or "",
                              uses=uses, call_costs=call_costs)
        rows = None if no_rows else session_rows(
            ctx, calls, uses=uses, call_costs=call_costs)
        return (sid,
                dig,
                rows,
                bb.finish(),
                bb.grams_u32() if keep_g else None)
    except Exception:
        return sid, None, None, None, None


def warm_local_bloom(path, keep_grams=False):
    """从本地 .jsonl 原始字节构建 16 KiB Bloom（scope='all'，不走 json.loads，含 \\uXXXX 兜底）。"""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return (None, None) if keep_grams else None
    return bloom_from_raw_bytes(data, keep_grams=keep_grams)


def _raw_bloom_worker(job):
    """子进程 worker：批量从本地 .jsonl 原始字节生成 Bloom 与可选 uint32 grams。"""
    items, keep_grams = job
    out = []
    for sid, path, fsig in items:
        try:
            with open(path, "rb") as fh:
                st = os.fstat(fh.fileno())
                if fsig is not None and (st.st_mtime_ns, st.st_size) != fsig:
                    fsig = (st.st_mtime_ns, st.st_size)
                data = fh.read()
        except OSError:
            continue
        if keep_grams:
            bf, gbytes = bloom_from_raw_bytes(data, keep_grams=True)
            out.append((sid, path, fsig, bf, gbytes))
        else:
            bf = bloom_from_raw_bytes(data, keep_grams=False)
            out.append((sid, path, fsig, bf, None))
    return out


def _scan_chunk(paths):
    """子进程：一段本地会话，逐文件扫描（失败降级到 None，已在内部处理）。

    返回 [(path, summary|None)] 而不是裸 summary：轮转切分后顺序与 changed 对不上，
    带 path 回来才能准确写回 _SCAN_FILES（否则会按位置错位）。
    """
    return [(p, _scan_existing(p)) for p in paths]


def _scan_light_file(path):
    """轻量通道：只解首页需要的行类型（失败降级为 None，与 _scan_existing 一致）。

    返回 (path, summary)：路径写在结果里，便于调用方回写。
    """
    try:
        s = scan_light(path)
    except FileNotFoundError:
        return path, None
    except Exception as e:
        print("token-trace: 跳过无法解析的会话 %s（%s: %s）"
              % (os.path.basename(path), type(e).__name__, e), file=sys.stderr)
        return path, None
    s["path"] = path
    s["id"] = os.path.basename(path)[:-6]
    return path, s


def _ext_rev(s, sig_maps):
    """外部源版本指纹：写入 s['_rev'] 供 Store/codex_parts/检索指纹判断整体变更。"""
    src = s.get("src") or ""
    f = s.get("file") or ""
    if src == "codex":
        # codex_parts.members(s) 依赖 _rev[3]（s['_ver']）核验全部同 SID 分片成员。
        return ("codex", f, sig_maps["codex"].get(f), s.get("_ver"),
                s.get("raw_calls"), s.get("calls"), s.get("pin"), s.get("pout"))
    if src == "antigravity":
        return ("antigravity", f, sig_maps["antigravity"].get(f))
    if src == "dsh":
        return ("dsh", f, sig_maps["dsh"].get(f))
    if src in _WHOLE_EXT_SOURCES:
        ver = s.get("_ver")
        if ver is not None:
            return (src, s.get("id"), ver,
                    s.get("raw_calls"), s.get("calls"), s.get("pin"), s.get("pout"),
                    s.get("mtime"), s.get("ai"))
        return (src, sig_maps.get(src + "_sig"),
                s.get("calls"), s.get("pin"), s.get("pout"), s.get("mtime"))
    return None


def _ext_digest_key(s, sig_maps, no_rows, keep_g):
    """外部源会话的摘要缓存键：仅当该会话 digest/rows 实际依赖的文件变化时重算。"""
    src = s.get("src") or ""
    f = s.get("file") or ""
    if src == "codex":
        # _ext_digest_worker 只解析胜出分片 s["file"]，不依赖其他分片或合并计数。
        return ("codex", f, sig_maps["codex"].get(f), no_rows, keep_g)
    rev = _ext_rev(s, sig_maps)
    if rev is None:
        return None
    return rev + (no_rows, keep_g)


def refresh_codex_own(s, own):
    """仅重解析指定 Codex 会话已知分片（走进程内尾部增量检查点），不枚举全库。

    返回:
      - {}   : 已知分片均未变
      - dict : sid -> 新摘要（含 _ver/_rev，不含旧 digest/rows/bloom）
      - None : 分片缺失、错误、根会话分组变更或出现未预期结构，调用方回退全量重扫
    """
    if not own or not s:
        return None
    try:
        from sources import bridge, codex
    except ImportError:
        return None
    new_sigs = {}
    changed_paths = []
    for p, expected in own:
        if not p or not isinstance(expected, tuple):
            return None
        try:
            st = os.stat(p)
        except OSError:
            return None
        fsig = (st.st_mtime_ns, st.st_size)
        new_sigs[p] = fsig
        if fsig != expected:
            changed_paths.append(p)
    if not changed_paths:
        return {}
    items = []
    parsed_new = {}
    mtimes = {}
    root_sids = set()
    for p, _expected in own:
        fsig = new_sigs[p]
        hit = _EXT_CODEX_FILES.get(p) if p not in changed_paths else None
        if hit is not None and hit[0] == fsig and hit[1] is not None:
            r = hit[1]
        else:
            try:
                r = codex._parse_cached(p)
            except Exception:
                return None
            if r is None:
                return None
            parsed_new[p] = (fsig, r)
        rsid = r.get("sid")
        if not rsid:
            return None
        root_sids.add(rsid)
        items.append((p, r))
        mtimes[p] = fsig[0] / 1e9
    if len(root_sids) != 1:
        return None
    root_sid = next(iter(root_sids))
    try:
        merged_list = bridge.merge_files("codex", items, mtime_map=mtimes)
    except Exception:
        return None
    if not merged_list:
        return None
    new_group_sig = tuple((p, new_sigs[p]) for p, _ in own)
    updates = {}
    for summ in merged_list:
        sid = summ.get("id") or ""
        if not sid:
            return None
        raw_sid = sid[6:] if sid.startswith("codex-") else sid
        if raw_sid == root_sid:
            summ["_ver"] = new_group_sig
        else:
            summ["_ver"] = tuple(
                (p, new_sigs[p]) for p, r in items
                if (r.get("meta") or {}).get("tid") == raw_sid
            ) or new_group_sig
        rev = _ext_rev(summ, {"codex": new_sigs})
        if not rev:
            return None
        summ["_rev"] = rev
        updates[sid] = summ
    if s.get("id") != "codex-" + root_sid or s.get("id") not in updates:
        return None
    for p, pair in parsed_new.items():
        _EXT_CODEX_FILES[p] = pair
        if _IC.enabled():
            _EXT_CODEX_PENDING.add(p)
    _EXT_CODEX_MERGED.pop(root_sid, None)
    _EXT_DEEP_CACHE["sig"] = None
    return updates


def _attach_ext_digests(external, sig_maps=None, no_rows=False, keep_g=False):
    """串行路径下为外部源会话补齐 digest / rows / bloom（命中逐会话增量缓存时零开销）。"""
    for s in external:
        if s.get("digest"):
            continue
        sid = s.get("id") or ""
        dkey = _ext_digest_key(s, sig_maps, no_rows, keep_g) if sig_maps else None
        hit = _EXT_DIGEST_CACHE.get(sid) if dkey is not None else None
        if hit is not None and hit[0] == dkey:
            _, d, rows, blm, grams = hit
        else:
            _sid, d, rows, blm, grams = _ext_digest_worker(s)
            if d and dkey is not None:
                _EXT_DIGEST_CACHE[sid] = (dkey, d, rows, blm, grams)
        if d:
            s["digest"] = d
            if rows:
                s["rows_b"], s["rows_c"], s["uses"] = rows
            if blm:
                s["bloom"] = blm
                s["bloom_scope"] = "blocks" if s.get("src") == "codex" else "all"
            if grams is not None:
                s["_grams"] = grams


_EMPTY_EXT = []


def _scan_sources(changed, force, light=False, local_ws=None):
    """大库让 worker 处理 WorkBuddy，外部源同时进同一个池 —— 三者真正并发。

    关键在“同时提交”与“逐文件增量”：
    - 首次冷启动把本地扫描、外部扫描与摘要排进同一个进程池，并在 deep-only 下优先把
      Codex 摘要任务排在 WorkBuddy 小文件之前，避免超大会话落在队列尾端空等；
    - 活跃会话持续追加写入导致 60 s TTL 到期时，按文件/源级增量缓存只重扫变更的那一两个
      文件并复用其余会话的 digest/rows/bloom，避免整库重扫卡顿。
    """
    try:
        from sources import bridge
        ext_by_src = bridge.source_sigs()
        ext_sig = bridge._sig(ext_by_src)
        non_cx_by_src = ({k: v for k, v in ext_by_src.items() if k != "codex"}
                         if ext_by_src else {})
        non_cx_sig = bridge._sig(non_cx_by_src) if non_cx_by_src else ()
    except Exception:
        bridge, ext_by_src, ext_sig, non_cx_sig = None, None, None, ()
    no_rows = bool(os.environ.get("TRACE_NO_ROWS"))
    keep_g = bool(os.environ.get("_TT_CACHE_GRAMS"))

    if force:
        _EXT_CODEX_FILES.clear()
        _EXT_CODEX_PENDING.clear()
        _EXT_CODEX_MERGED.clear()
        _EXT_AGY_FILES.clear()
        _EXT_DSH_FILES.clear()
        _EXT_SRC_CACHE.clear()
        _EXT_DIGEST_CACHE.clear()

    ext_cached = None
    ext_light_reuse = None
    non_cx_cached = None
    non_cx_from_disk = False
    if not force and ext_sig is not None:
        if (_EXT_DEEP_CACHE["sig"] == ext_sig
                and _EXT_DEEP_CACHE["no_rows"] == no_rows
                and _EXT_DEEP_CACHE["out"] is not None):
            ext_cached = _EXT_DEEP_CACHE["out"]
        elif _IC.enabled() and non_cx_sig:
            disk_ext = _IC.load_ext_bundle(non_cx_sig, no_rows)
            if disk_ext is not None:
                if not (ext_by_src and ext_by_src.get("codex")):
                    ext_cached = disk_ext
                    non_cx_from_disk = True
                    if bridge is not None:
                        bridge._CACHE["sig"] = ext_sig
                        bridge._CACHE["out"] = disk_ext
                    _EXT_DEEP_CACHE.update(sig=ext_sig, non_cx_sig=non_cx_sig,
                                           no_rows=no_rows, out=disk_ext)
                else:
                    filtered_non_cx = [
                        s for s in disk_ext
                        if isinstance(s, dict) and s.get("src") != "codex"
                    ]
                    if filtered_non_cx:
                        non_cx_cached = filtered_non_cx
                        non_cx_from_disk = True
        if (ext_cached is None and bridge is not None
                and bridge._CACHE.get("sig") == ext_sig
                and bridge._CACHE.get("out") is not None):
            if light:
                ext_cached = bridge._CACHE.get("out")
            else:
                # light 阶段刚扫完的外部源摘要（签名完全一致）：deep 阶段直接复用，
                # 省掉第 2 遍重扫外部源，只需补算未命中的 digest / rows。
                # 浅拷贝每个条目，避免并发改写主线程仍持有的轻索引视图。
                ext_light_reuse = [dict(s) for s in bridge._CACHE["out"]]
    if ext_sig == ():
        # 无任何外部源文件：复用同一个空列表单例，保持 scan_all() 的 `is ext` 缓存命中语义
        ext_cached = _EMPTY_EXT
        ext_light_reuse = None
        if not light:
            _EXT_DEEP_CACHE.update(sig=ext_sig, non_cx_sig=(), no_rows=no_rows, out=ext_cached)

    need_ext = ext_cached is None
    if not changed and not need_ext:
        return ext_cached, None

    def save_one(path, summary):
        if summary is None:
            _SCAN_FILES.pop(path, None)
        else:
            sig = sigs.get(path)
            if sig is not None:
                if local_ws is not None:
                    summary["ws"] = local_ws[path]
                _SCAN_FILES[path] = sig, summary

    def remember_ext(ext_list):
        # 同一来源版本贯穿摘要、LRU、全文检索和磁盘倒排。去掉与来源无关的建库开关。
        for item in ext_list:
            rev = _ext_rev(item, sig_maps)
            if rev:
                item["_rev"] = rev
        if bridge is not None and ext_sig is not None:
            bridge._CACHE["sig"] = ext_sig
            bridge._CACHE["out"] = ext_list
        if not light and ext_sig is not None:
            _EXT_DEEP_CACHE.update(sig=ext_sig, non_cx_sig=non_cx_sig,
                                   no_rows=no_rows, out=ext_list)
            if _IC.enabled() and not non_cx_from_disk and non_cx_sig:
                # Codex 已由按文件/按会话表增量落盘；ext_bundle 仅存非 Codex 会话并以
                # 独立签名 non_cx_sig 键控，避免 Codex 变化导致整包重写或跳过读取。
                non_cx = [s for s in ext_list if s.get("src") != "codex"]
                if non_cx:
                    _IC.save_ext_bundle(non_cx_sig, no_rows, non_cx, explicit=force)

    def _persist_deep(scanned_paths, ext_list):
        if light or not _IC.enabled():
            return
        loc_items = []
        ng_entries = []
        for p in scanned_paths:
            hit = _SCAN_FILES.get(p)
            if not hit:
                continue
            sig_p, summ = hit
            grams = summ.pop("_grams", None)
            loc_items.append((p, sig_p, summ))
            if grams is not None and not summ.get("_priv_stub") and not _IC.is_private(summ):
                ng_entries.append((summ["id"], sig_p, "blocks", grams))
        if ext_list:
            cx_dig_save = []
            for s in ext_list:
                grams = s.pop("_grams", None)
                if grams is not None and not s.get("_priv_stub") and not _IC.is_private(s):
                    if s.get("_rev"):
                        # 与 bloom_scope 同口径：Codex lean bloom 不含 reasoning 可见摘要，
                        # 标 blocks 让 scope=all/outputs 的倒排筛选不把它当已同步而剪掉。
                        ng_scope = "blocks" if s.get("src") == "codex" else "all"
                        ng_entries.append((s["id"], s["_rev"], ng_scope, grams))
                if s.get("src") == "codex" and s.get("digest"):
                    sid = s.get("id") or ""
                    if sid in dirty_cx_dig_sids:
                        wf = s.get("file") or ""
                        wsig = sig_maps["codex"].get(wf)
                        if wsig is not None:
                            rows_pack = (
                                (s["rows_b"], s["rows_c"], s["uses"])
                                if ("rows_b" in s and "rows_c" in s and "uses" in s)
                                else None
                            )
                            cx_dig_save.append((sid, wf, wsig, s, s["digest"], rows_pack, s.get("bloom")))
            if codex_file_save or codex_sigs_removed:
                _IC.save_codex_files_many(
                    codex_file_save,
                    alive_paths=set(sig_maps["codex"]) if codex_sigs_removed else None,
                    explicit=force)
            if cx_dig_save or codex_sigs_removed:
                live_cx_sids = {s.get("id") for s in ext_list if s.get("src") == "codex"}
                _IC.save_codex_digests_many(
                    cx_dig_save,
                    alive_sids=live_cx_sids if codex_sigs_removed else None,
                    no_rows=no_rows, explicit=force)
        if loc_items:
            _IC.save_local_many(loc_items, explicit=force)
        if ng_entries:
            _IC.update_ngrams(ng_entries, explicit=force)

    paths = [path for path, _ in changed]
    sigs = dict(changed)
    external = ext_cached
    local = None

    codex_sigs = ext_by_src.get("codex", ()) if ext_by_src else ()
    agy_sigs = ext_by_src.get("antigravity", ()) if ext_by_src else ()
    dsh_sigs = tuple(ext_by_src.get("dsh", ())) if ext_by_src else ()
    whole_sigs = {wsrc: (tuple(ext_by_src.get(wsrc, ())) if ext_by_src else ())
                  for wsrc in _WHOLE_EXT_SOURCES}
    sig_maps = {
        "codex": dict(codex_sigs),
        "antigravity": dict(agy_sigs),
        "dsh": dict(dsh_sigs),
        **{wsrc + "_sig": whole_sigs[wsrc] for wsrc in _WHOLE_EXT_SOURCES},
    }

    codex_changed = []
    codex_sizes = {}
    codex_file_save = []
    # 轻索引不写盘。全量阶段可能直接复用整个轻索引，也可能只重扫期间追加的文件。
    # 未变分片从内存补入本批，已删除或签名改变的路径不能沿用旧结果。
    if not light and _EXT_CODEX_PENDING:
        for p in _EXT_CODEX_PENDING:
            hit = _EXT_CODEX_FILES.get(p)
            if hit is not None and hit[0] == sig_maps["codex"].get(p):
                codex_file_save.append((p, hit[0], hit[1]))
        _EXT_CODEX_PENDING.clear()
    dirty_cx_dig_sids = set()
    codex_sigs_removed = False
    agy_changed = []
    dsh_changed = []
    dsh_sizes = {}
    dirty_whole_srcs = []
    reuse_ext_bytes = 0
    def _ext_file_size(s):
        sz = s.get("source_bytes") or 0
        if sz:
            return sz
        f = s.get("file")
        if not f:
            return 0
        src = s.get("src") or ""
        if src == "codex":
            fs = sig_maps["codex"].get(f)
            if fs is not None:
                return fs[1]
        elif src == "dsh":
            fs = sig_maps["dsh"].get(f)
            if fs is not None:
                return fs[1]
        elif src == "antigravity":
            asig = sig_maps["antigravity"].get(f)
            if asig:
                total = sum(sig[1] for sig in asig if sig)
                if total:
                    return total
        try:
            return os.path.getsize(f)
        except OSError:
            return 0

    if ext_light_reuse is not None:
        for s in ext_light_reuse:
            dkey = _ext_digest_key(s, sig_maps, no_rows, keep_g)
            hit = _EXT_DIGEST_CACHE.get(s.get("id") or "") if dkey is not None else None
            if hit is not None and hit[0] == dkey:
                continue
            reuse_ext_bytes += _ext_file_size(s)
    elif need_ext and bridge is not None:
        live_cx = set(sig_maps["codex"])
        for old_p in list(_EXT_CODEX_FILES):
            if old_p not in live_cx:
                _EXT_CODEX_FILES.pop(old_p, None)
                codex_sigs_removed = True
        missing_cx = {}
        for cf, fsig in codex_sigs:
            hit = _EXT_CODEX_FILES.get(cf)
            if hit is None or hit[0] != fsig:
                missing_cx[cf] = fsig
        if missing_cx and not force and _IC.enabled():
            disk_cx = _IC.load_codex_files_many(missing_cx)
            for cf, r_disk in disk_cx.items():
                _EXT_CODEX_FILES[cf] = (missing_cx[cf], r_disk)
        for cf, fsig in codex_sigs:
            hit = _EXT_CODEX_FILES.get(cf)
            if hit is None or hit[0] != fsig:
                codex_changed.append(cf)
                codex_sizes[cf] = fsig[1]
        if non_cx_cached is None:
            live_ag = set(sig_maps["antigravity"])
            for old_p in list(_EXT_AGY_FILES):
                if old_p not in live_ag:
                    _EXT_AGY_FILES.pop(old_p, None)
            for af, asig in agy_sigs:
                hit = _EXT_AGY_FILES.get(af)
                if hit is None or hit[0] != asig:
                    agy_changed.append(af)
            live_ds = set(sig_maps["dsh"])
            for old_p in list(_EXT_DSH_FILES):
                if old_p not in live_ds:
                    _EXT_DSH_FILES.pop(old_p, None)
            for df, dsig in dsh_sigs:
                hit = _EXT_DSH_FILES.get(df)
                if hit is None or hit[0] != dsig:
                    dsh_changed.append(df)
                    dsh_sizes[df] = dsig[1]
            for wsrc in _WHOLE_EXT_SOURCES:
                wsig = whole_sigs[wsrc]
                if not wsig:
                    _EXT_SRC_CACHE.pop(wsrc, None)
                elif _EXT_SRC_CACHE.get(wsrc, (None,))[0] != wsig:
                    dirty_whole_srcs.append(wsrc)

    def _apply_cached_digest(s):
        """若该外部会话 digest 命中逐会话缓存，直接挂上并返回 True。"""
        if s.get("digest"):
            return True
        sid = s.get("id") or ""
        dkey = _ext_digest_key(s, sig_maps, no_rows, keep_g)
        hit = _EXT_DIGEST_CACHE.get(sid) if dkey is not None else None
        if hit is None or hit[0] != dkey:
            return False
        _, d, rows, blm, grams = hit
        if d:
            s["digest"] = d
            if rows:
                s["rows_b"], s["rows_c"], s["uses"] = rows
            if blm:
                s["bloom"] = blm
                s["bloom_scope"] = "blocks" if s.get("src") == "codex" else "all"
            if grams is not None:
                s["_grams"] = grams
        return bool(d)

    def _load_disk_codex_digests(part):
        if light or force or not _IC.enabled() or not part:
            return
        wanted = {}
        by_sid = {}
        for s in part:
            if s.get("src") != "codex" or s.get("digest") or skip_codex_deep(s):
                continue
            sid = s.get("id") or ""
            dkey = _ext_digest_key(s, sig_maps, no_rows, keep_g)
            hit = _EXT_DIGEST_CACHE.get(sid) if dkey is not None else None
            if hit is not None and hit[0] == dkey:
                continue
            wf = s.get("file") or ""
            wsig = sig_maps["codex"].get(wf)
            if wsig is not None:
                wanted[sid] = (wf, wsig, s)
                by_sid[sid] = (s, dkey)
        if not wanted:
            return
        loaded = _IC.load_codex_digests_many(wanted, no_rows=no_rows)
        for sid, (d, rows, blm) in loaded.items():
            s, dkey = by_sid[sid]
            if dkey is not None:
                _EXT_DIGEST_CACHE[sid] = (dkey, d, rows, blm, None)
            s["digest"] = d
            if rows:
                s["rows_b"], s["rows_c"], s["uses"] = rows
            if blm:
                s["bloom"] = blm
                s["bloom_scope"] = "blocks"

    def _attach_codex_packs(part, cx_packs):
        if not cx_packs:
            return
        for s in part:
            pack = cx_packs.pop(s.get("file"), None)
            if pack is None or s.get("digest") or skip_codex_deep(s):
                continue
            d, rows, blm, grams = pack
            dkey = _ext_digest_key(s, sig_maps, no_rows, keep_g)
            if d:
                sid = s.get("id") or ""
                if dkey is not None:
                    _EXT_DIGEST_CACHE[sid] = (dkey, d, rows, blm, grams)
                dirty_cx_dig_sids.add(sid)
                s["digest"] = d
                if rows:
                    s["rows_b"], s["rows_c"], s["uses"] = rows
                if blm:
                    s["bloom"] = blm
                    s["bloom_scope"] = "blocks"
                if grams is not None:
                    s["_grams"] = grams
        cx_packs.clear()

    def _attach_ext_packs(part, packs):
        if not packs:
            return
        for s in part:
            pack = packs.pop(s.get("file"), None)
            if pack is None or s.get("digest"):
                continue
            d, rows, blm, grams = pack
            dkey = _ext_digest_key(s, sig_maps, no_rows, keep_g)
            if d:
                sid = s.get("id") or ""
                if dkey is not None:
                    _EXT_DIGEST_CACHE[sid] = (dkey, d, rows, blm, grams)
                s["digest"] = d
                if rows:
                    s["rows_b"], s["rows_c"], s["uses"] = rows
                if blm:
                    s["bloom"] = blm
                    s["bloom_scope"] = "all"
                if grams is not None:
                    s["_grams"] = grams
        packs.clear()

    def _prune_digest_cache(ext_list):
        live_ids = {s.get("id") for s in ext_list}
        for old_sid in list(_EXT_DIGEST_CACHE):
            if old_sid not in live_ids:
                _EXT_DIGEST_CACHE.pop(old_sid, None)

    def _assemble_codex(new_items):
        defer_write = light and _IC.can_write(explicit=force) and _IC.options()["save_index"]
        for p, r in new_items:
            fsig = sig_maps["codex"].get(p)
            if r is not None and fsig is not None:
                _EXT_CODEX_FILES[p] = (fsig, r)
                if defer_write:
                    _EXT_CODEX_PENDING.add(p)
                elif not light:
                    codex_file_save.append((p, fsig, r))
            elif r is None:
                _EXT_CODEX_FILES.pop(p, None)
        groups = {}
        sid_order = []
        for p, fsig in codex_sigs:
            hit = _EXT_CODEX_FILES.get(p)
            if hit is None or hit[1] is None:
                continue
            r = hit[1]
            sid = r["sid"]
            g = groups.get(sid)
            if g is None:
                g = []
                groups[sid] = g
                sid_order.append(sid)
            g.append((p, fsig, r))
        # 清理已消失的 sid 缓存，防止长期运行堆积
        for old_sid in list(_EXT_CODEX_MERGED):
            if old_sid not in groups:
                _EXT_CODEX_MERGED.pop(old_sid, None)
        out_cx = []
        dirty_items = []
        dirty_mtimes = {}
        dirty_sigs = {}
        dirty_slots = {}
        for sid in sid_order:
            members = groups[sid]
            gsig = tuple((p, fsig) for p, fsig, _ in members)
            mhit = _EXT_CODEX_MERGED.get(sid)
            if mhit is not None and mhit[0] == gsig:
                out_cx.extend(dict(x) for x in mhit[1])
            else:
                dirty_slots[sid] = len(out_cx)
                out_cx.append(None)
                dirty_sigs[sid] = gsig
                for p, fsig, r in members:
                    dirty_items.append((p, r))
                    dirty_mtimes[p] = fsig[0] / 1e9
        if dirty_items:
            merged_list = bridge.merge_files("codex", dirty_items, mtime_map=dirty_mtimes)
            file_to_group = {p: r["sid"] for p, r in dirty_items}
            by_group = {}
            for summ in merged_list:
                raw_sid = summ["id"][6:] if summ["id"].startswith("codex-") else summ["id"]
                gs = file_to_group.get(summ.get("file")) or raw_sid
                if raw_sid == gs:
                    summ["_ver"] = dirty_sigs[gs]
                else:
                    summ["_ver"] = tuple(
                        (p, fsig) for p, fsig, r in groups[gs]
                        if (r.get("meta") or {}).get("tid") == raw_sid
                    ) or dirty_sigs[gs]
                by_group.setdefault(gs, []).append(summ)
            for gs, summs in by_group.items():
                slot = dirty_slots.get(gs)
                if slot is not None:
                    _EXT_CODEX_MERGED[gs] = (dirty_sigs[gs], summs)
                    out_cx[slot] = [dict(x) for x in summs]
        flat_cx = []
        for entry in out_cx:
            if isinstance(entry, list):
                flat_cx.extend(entry)
            elif entry is not None:
                flat_cx.append(entry)
        return flat_cx

    def _assemble_agy(new_items):
        for p, s in new_items:
            asig = sig_maps["antigravity"].get(p)
            if s is not None and asig is not None:
                _EXT_AGY_FILES[p] = (asig, s)
            elif s is None:
                _EXT_AGY_FILES.pop(p, None)
        out_ag = []
        for p, _asig in agy_sigs:
            hit = _EXT_AGY_FILES.get(p)
            if hit is not None and hit[1] is not None:
                out_ag.append(dict(hit[1]))
        return out_ag

    def _assemble_dsh(new_items):
        for p, s in new_items:
            dsig = sig_maps["dsh"].get(p)
            if s is not None and dsig is not None:
                _EXT_DSH_FILES[p] = (dsig, s)
            elif s is None:
                _EXT_DSH_FILES.pop(p, None)
        out_ds = []
        for p, _dsig in dsh_sigs:
            hit = _EXT_DSH_FILES.get(p)
            if hit is not None and hit[1] is not None:
                out_ds.append(dict(hit[1]))
        return out_ds

    def _cached_whole_src(src_name):
        hit = _EXT_SRC_CACHE.get(src_name)
        return [dict(s) for s in hit[1]] if hit else []

    total_local_bytes = sum(size for _, (_, size) in changed)
    total_codex_bytes = sum(codex_sizes.values()) + sum(dsh_sizes.values())
    # AGY 有多份独立 SQLite 库，不能仅按另外几种来源的体量决定是否并行。
    agy_sizes = {p: sum(sig[1] for sig in sig_maps["antigravity"][p] if sig)
                 for p in agy_changed}
    total_bytes = total_local_bytes + total_codex_bytes + reuse_ext_bytes + sum(agy_sizes.values())
    # 轻量路径单核已达 ~200 MB/s，实测 82 MiB 启 7 核仅省 238 ms 却抬高 4.1× 峰值 PSS；
    # 仅在待扫变更语料足够大时启用并行（活跃会话单文件追加直接走进程内增量快路径）。
    min_mb = (192 if os.name == "nt" else 128) if light else (32 if os.name == "nt" else 24)
    big_enough = total_bytes >= min_mb * 1024 * 1024
    ext_task_cnt = (len(ext_light_reuse) if ext_light_reuse is not None
                    else (len(codex_changed) + len(agy_changed) + len(dsh_changed) + len(dirty_whole_srcs)))
    has_multi_tasks = (len(paths) + ext_task_cnt) >= 4
    use_pool = (big_enough and has_multi_tasks) or (
        not light and need_ext and ext_task_cnt >= 4
        and (total_codex_bytes >= 16 * 1024 * 1024
             or reuse_ext_bytes >= 16 * 1024 * 1024
             or total_local_bytes >= 16 * 1024 * 1024))
    if _SHUTDOWN_EV.is_set():
        return [], []
    if _can_spawn_pool() and use_pool:
        try:
            import multiprocessing
            from concurrent.futures import FIRST_COMPLETED, wait
            est_tasks = len(paths) + (ext_task_cnt if need_ext else 0)
            cpu = _cpu_workers()
            # 小/中语料（<512 MiB）light 封顶 4 核控制峰值 PSS；大语料（>=512 MiB，如 5 GB Codex）
            # 放开至 6/8 核以免拖慢首页冷启动（低内存机仍由下方 avail < 1500 MB 兜底收敛至 2 核）。
            if light:
                cap = 4 if total_bytes < 512 * 1024 * 1024 else (6 if total_bytes < 1024 * 1024 * 1024 else 8)
            else:
                cap = 6
            by_size = max(2, int(total_bytes // (16 * 1024 * 1024)))
            workers = min(cap, cpu, max(2, est_tasks), by_size)
            try:
                from core import memory as _mem
                avail = _mem.live_available_mb()
                if avail is not None and avail < 1500:
                    workers = min(workers, 2)
            except Exception:
                pass
            if workers > 1 and not multiprocessing.current_process().daemon:
                mp_ctx = _mp_ctx()
                with _TrackedPool(workers, mp_ctx) as pool:
                    dig_futs = {}
                    f_exts = []
                    f_agy_batch = []
                    f_agy_deep = []
                    f_dsh_batch = []
                    f_dsh_deep = []
                    f_codex_single, f_codex_batch, f_codex_deep = [], [], []
                    cx_packs = {}
                    ag_packs = {}
                    ds_packs = {}

                    def _submit_digests(part, weight_fn):
                        todo = [s for s in part
                                if not skip_codex_deep(s) and not _apply_cached_digest(s)]
                        for s in sorted(todo, key=lambda x: -weight_fn(x)):
                            dkey = _ext_digest_key(s, sig_maps, no_rows, keep_g)
                            dig_futs[pool.submit(_ext_digest_worker, s)] = (s.get("id") or "", dkey)

                    if ext_light_reuse is not None:
                        external = ext_light_reuse
                        _load_disk_codex_digests(external)
                        # 外部源摘要已在 light 阶段拿到：立即按大到小派发未命中缓存的 digest 任务，
                        # 与本地 WorkBuddy 全量扫描真正并行，省去第 2 遍外部重扫。
                        def _ext_weight(s):
                            w = _ext_file_size(s) or (s.get("calls") or 0) * 4096
                            fp = s.get("file") or ""
                            if s.get("src") == "codex" and fp.endswith((".zst", ".zstd")):
                                w *= 3
                            return w

                        _submit_digests(external, _ext_weight)
                    elif need_ext:
                        # 跨外部源统一按估算耗时降序（LPT）派发，防止 Codex 大文件或 .zst 排在
                        # 全部 AGY 小批之后形成 FIFO 尾延迟。按实测吞吐折算：AGY≈1×，Codex .jsonl≈3×，.zst≈9×。
                        ext_jobs = []
                        for n in dirty_whole_srcs:
                            ext_jobs.append((0, "whole", n))
                        if not light:
                            for p in sorted(agy_sizes, key=agy_sizes.get, reverse=True):
                                ext_jobs.append((agy_sizes.get(p, 0) * 2, "agy_deep", p))
                            for p in sorted(dsh_changed, key=lambda x: -dsh_sizes.get(x, 0)):
                                ext_jobs.append((dsh_sizes.get(p, 0) * 6, "dsh_deep", p))
                        else:
                            for chunk in _agy_batches(agy_sizes):
                                ext_jobs.append((sum(agy_sizes.get(p, 0) for _, p in chunk), "agy", chunk))
                            if dsh_changed:
                                ds_order = sorted(dsh_changed, key=lambda p: -dsh_sizes.get(p, 0))
                                step = 4 if len(ds_order) >= 6 else len(ds_order)
                                for i in range(0, len(ds_order), step):
                                    chunk = [("dsh", p) for p in ds_order[i:i + step]]
                                    ext_jobs.append((sum(dsh_sizes.get(p, 0) for _, p in chunk) * 3, "dsh", chunk))
                        # LPT 调度：大文件排最前单独派发，避免尾部慢任务；<512 KB 小文件按 8 个打包减少 IPC 往返。
                        # 多分片会话（实测 134 文件仅 22 会话、112 个非胜出分片）不能对全部分片跑 deep，
                        # 否则浪费数倍 CPU 解码会被丢弃的分片；统一先走轻量 parse_one，再仅对胜出分片算摘要。
                        if codex_changed:
                            def _cx_weight(p):
                                sz = codex_sizes.get(p, 0)
                                return sz * 3 if p.endswith((".zst", ".zstd")) else sz
                            pred_winners = set()
                            if not light and (not _IC.enabled() or force) and len(codex_changed) >= 2:
                                try:
                                    by_sid = {}
                                    for p, psid in pool.map(_peek_codex_deep_key, codex_changed):
                                        if not psid:
                                            continue
                                        w = _cx_weight(p)
                                        prev = by_sid.get(psid)
                                        if prev is None or w > prev[0]:
                                            by_sid[psid] = (w, p)
                                    pred_winners = {p for _, p in by_sid.values()}
                                except Exception:
                                    pred_winners = set()
                            cx_order = sorted(codex_changed, key=lambda p: -_cx_weight(p))
                            cx_rest = []
                            for p in cx_order:
                                if p in pred_winners:
                                    ext_jobs.append((_cx_weight(p) * 3, "cx_deep", p))
                                else:
                                    cx_rest.append(p)
                            cx_big = [p for p in cx_rest if _cx_weight(p) >= 512 * 1024]
                            cx_small = [p for p in cx_rest if _cx_weight(p) < 512 * 1024]
                            for p in cx_big:
                                ext_jobs.append((_cx_weight(p) * 3, "cx_single", p))
                            for i in range(0, len(cx_small), 8):
                                chunk = [("codex", p) for p in cx_small[i:i + 8]]
                                ext_jobs.append((sum(_cx_weight(p) for _, p in chunk) * 3, "cx_batch", chunk))
                        ext_jobs.sort(key=lambda item: -item[0])
                        for _w, kind, payload in ext_jobs:
                            if kind == "cx_deep":
                                f_codex_deep.append(pool.submit(_scan_codex_deep_file, (payload, no_rows, keep_g)))
                            elif kind == "cx_single":
                                f_codex_single.append(pool.submit(_scan_ext_file, ("codex", payload)))
                            elif kind == "cx_batch":
                                f_codex_batch.append(pool.submit(_scan_ext_chunk, payload))
                            elif kind == "agy":
                                f_agy_batch.append(pool.submit(_scan_ext_chunk, payload))
                            elif kind == "agy_deep":
                                f_agy_deep.append(pool.submit(_scan_agy_deep_file, (payload, no_rows, keep_g)))
                            elif kind == "dsh":
                                f_dsh_batch.append(pool.submit(_scan_ext_chunk, payload))
                            elif kind == "dsh_deep":
                                f_dsh_deep.append(pool.submit(_scan_dsh_deep_file, (payload, no_rows, keep_g)))
                            else:
                                f_exts.append((payload, pool.submit(_scan_one_source, payload)))
                    order = sorted(paths, key=lambda p: -sigs[p][1])
                    wb_big = [p for p in order if sigs[p][1] >= 512 * 1024]
                    wb_small = [p for p in order if sigs[p][1] < 512 * 1024]
                    # deep-only 且 Codex 任务足以填满池时，先把 Codex digest 抢先排到
                    # WorkBuddy 之前，消除大 rollout 在 FIFO 队列末尾长尾空等。
                    defer_wb = (not light and need_ext and ext_light_reuse is None
                                and (len(f_codex_single) + len(f_codex_batch) + len(f_codex_deep)) >= workers)
                    futs_single, futs_batch = [], []
                    fut_single_map, fut_batch_set = {}, set()
                    if light:
                        futs_single = [pool.submit(_scan_light_file, p) for p in wb_big]
                        futs_batch = [pool.submit(_scan_light_chunk, wb_small[i:i + 8])
                                      for i in range(0, len(wb_small), 8)]
                    elif not defer_wb:
                        fut_single_map = {pool.submit(_scan_existing, p): p for p in wb_big}
                        fut_batch_set = {pool.submit(_scan_chunk, wb_small[i:i + 8])
                                         for i in range(0, len(wb_small), 8)}
                    ext_had_error = False
                    if need_ext and ext_light_reuse is None:
                        external = []
                        if bridge is not None:
                            new_cx = []
                            for f in f_codex_deep:
                                p_cx, r_cx, pack_cx = f.result()
                                if r_cx is None:
                                    ext_had_error = True
                                elif pack_cx is not None:
                                    cx_packs[p_cx] = pack_cx
                                new_cx.append((p_cx, r_cx))
                            for f in f_codex_single:
                                it = f.result()
                                if it[1] is None:
                                    ext_had_error = True
                                new_cx.append(it)
                            f_codex_single.clear()
                            for f in f_codex_batch:
                                for it in f.result():
                                    if it[1] is None:
                                        ext_had_error = True
                                    new_cx.append(it)
                            f_codex_batch.clear()
                            part = _assemble_codex(new_cx)
                            if not light and part:
                                _attach_codex_packs(part, cx_packs)
                                _load_disk_codex_digests(part)
                            cx_packs.clear()
                            external.extend(part)
                            if not light and part:
                                def _cx_dig_weight(s):
                                    fp = s.get("file") or ""
                                    sz = sig_maps["codex"].get(fp, (0, 0))[1]
                                    if fp.endswith((".zst", ".zstd")):
                                        sz *= 3
                                    return sz or (s.get("calls") or 0)
                                _submit_digests(part, _cx_dig_weight)
                        if defer_wb:
                            fut_single_map = {pool.submit(_scan_existing, p): p for p in wb_big}
                            fut_batch_set = {pool.submit(_scan_chunk, wb_small[i:i + 8])
                                             for i in range(0, len(wb_small), 8)}
                        if non_cx_cached is not None:
                            external.extend(dict(s) for s in non_cx_cached)
                        elif bridge is not None:
                            new_ag = []
                            for f in f_agy_deep:
                                p_ag, s_ag, pack_ag = f.result()
                                if s_ag is None:
                                    ext_had_error = True
                                elif pack_ag is not None:
                                    ag_packs[p_ag] = pack_ag
                                new_ag.append((p_ag, s_ag))
                            f_agy_deep.clear()
                            for f in f_agy_batch:
                                for it in f.result():
                                    if it[1] is None:
                                        ext_had_error = True
                                    new_ag.append(it)
                            f_agy_batch.clear()
                            part = _assemble_agy(new_ag)
                            if not light and part:
                                _attach_ext_packs(part, ag_packs)
                            ag_packs.clear()
                            external.extend(part)
                            if not light and part:
                                _submit_digests(part, lambda s: (s.get("calls") or 0))
                            new_ds = []
                            for f in f_dsh_deep:
                                p_ds, s_ds, pack_ds = f.result()
                                if s_ds is None:
                                    ext_had_error = True
                                elif pack_ds is not None:
                                    ds_packs[p_ds] = pack_ds
                                new_ds.append((p_ds, s_ds))
                            f_dsh_deep.clear()
                            for f in f_dsh_batch:
                                for it in f.result():
                                    if it[1] is None:
                                        ext_had_error = True
                                    new_ds.append(it)
                            f_dsh_batch.clear()
                            part = _assemble_dsh(new_ds)
                            if not light and part:
                                _attach_ext_packs(part, ds_packs)
                            ds_packs.clear()
                            external.extend(part)
                            if not light and part:
                                _submit_digests(
                                    part,
                                    lambda s: (sig_maps["dsh"].get(s.get("file"), (0, 0))[1]
                                               or s.get("calls") or 0))
                        if non_cx_cached is None:
                            for src_name, f in f_exts:
                                raw_part = f.result()
                                if raw_part is None:
                                    ext_had_error = True
                                    part = _cached_whole_src(src_name)
                                else:
                                    _EXT_SRC_CACHE[src_name] = (whole_sigs[src_name], raw_part)
                                    part = [dict(s) for s in raw_part]
                                external.extend(part)
                                if not light and part:
                                    _submit_digests(part, lambda s: (s.get("calls") or 0))
                            f_exts.clear()
                            for wsrc in _WHOLE_EXT_SOURCES:
                                if wsrc not in dirty_whole_srcs:
                                    part = _cached_whole_src(wsrc)
                                    external.extend(part)
                                    if not light and part:
                                        _submit_digests(part, lambda s: (s.get("calls") or 0))
                    if light:
                        local = []
                        for f in futs_single:
                            s = f.result()[1]
                            if s:
                                local.append(s)
                        for f in futs_batch:
                            for _p, s in f.result():
                                if s:
                                    local.append(s)
                    else:
                        # 流式回收每个已完成 future：用 wait(FIRST_COMPLETED) 分批取出并解除引用，
                        # 反序列化后立刻入表并释放已完成 Future，避免在内存中同时保留双份结果。
                        pending_local = set(fut_single_map) | fut_batch_set
                        fut_batch_set.clear()
                        while pending_local:
                            done_local, pending_local = wait(
                                pending_local, return_when=FIRST_COMPLETED)
                            for f in done_local:
                                p = fut_single_map.pop(f, None)
                                if p is not None:
                                    save_one(p, f.result())
                                else:
                                    for p2, s2 in f.result():
                                        save_one(p2, s2)
                    if dig_futs:
                        ext_by_id = {s.get("id"): s for s in external}
                        pending_dig = set(dig_futs)
                        while pending_dig:
                            done_dig, pending_dig = wait(
                                pending_dig, return_when=FIRST_COMPLETED)
                            for f in done_dig:
                                _exp_sid, dkey = dig_futs.pop(f)
                                sid, d, rows, blm, grams = f.result()
                                if d:
                                    if dkey is not None:
                                        _EXT_DIGEST_CACHE[sid] = (dkey, d, rows, blm, grams)
                                    s = ext_by_id.get(sid)
                                    if s is not None:
                                        if s.get("src") == "codex":
                                            dirty_cx_dig_sids.add(sid)
                                        s["digest"] = d
                                        if rows:
                                            s["rows_b"], s["rows_c"], s["uses"] = rows
                                        if blm:
                                            s["bloom"] = blm
                                            s["bloom_scope"] = "blocks" if s.get("src") == "codex" else "all"
                                        if grams is not None:
                                            s["_grams"] = grams
                    if need_ext:
                        if not light:
                            _prune_digest_cache(external)
                        if not ext_had_error:
                            remember_ext(external)
                    _persist_deep(paths, external if need_ext else None)
                return external, local
        except (ImportError, OSError, RuntimeError):
            pass  # 部署环境禁止创建子进程时仍可生成完整索引。
    if _SHUTDOWN_EV.is_set():
        return [], []

    def _scan_external_incremental():
        if bridge is None:
            return _external_summaries(force), False
        out_ext = []
        had_err = False
        new_cx = []
        cx_packs = {}
        known_cx_winners = (
            {d.get("file") for _, ds in _EXT_CODEX_MERGED.values() for d in ds
             if d.get("file") and not skip_codex_deep(d)}
            if (not light and len(codex_changed) == 1) else set()
        )
        for p in codex_changed:
            if not light and len(codex_changed) == 1 and p in known_cx_winners and codex_sizes.get(p, 0) >= 1024 * 1024:
                p_cx, r_cx, pack_cx = _scan_codex_deep_file((p, no_rows, keep_g))
                if r_cx is None:
                    had_err = True
                elif pack_cx is not None:
                    cx_packs[p_cx] = pack_cx
                new_cx.append((p_cx, r_cx))
            else:
                it = _scan_ext_file(("codex", p))
                if it[1] is None:
                    had_err = True
                new_cx.append(it)
        cx_part = _assemble_codex(new_cx)
        if not light and cx_part:
            _attach_codex_packs(cx_part, cx_packs)
            _load_disk_codex_digests(cx_part)
        cx_packs.clear()
        out_ext.extend(cx_part)
        if non_cx_cached is not None:
            out_ext.extend(dict(s) for s in non_cx_cached)
            return out_ext, had_err
        new_ag = []
        ag_packs_seq = {}
        for p in agy_changed:
            if not light:
                p_ag, s_ag, pack_ag = _scan_agy_deep_file((p, no_rows, keep_g))
                if s_ag is None:
                    had_err = True
                elif pack_ag is not None:
                    ag_packs_seq[p_ag] = pack_ag
                new_ag.append((p_ag, s_ag))
            else:
                it = _scan_ext_file(("antigravity", p))
                if it[1] is None:
                    had_err = True
                new_ag.append(it)
        ag_part = _assemble_agy(new_ag)
        if not light and ag_part:
            _attach_ext_packs(ag_part, ag_packs_seq)
        out_ext.extend(ag_part)
        new_ds = []
        ds_packs_seq = {}
        for p in dsh_changed:
            if not light:
                p_ds, s_ds, pack_ds = _scan_dsh_deep_file((p, no_rows, keep_g))
                if s_ds is None:
                    had_err = True
                elif pack_ds is not None:
                    ds_packs_seq[p_ds] = pack_ds
                new_ds.append((p_ds, s_ds))
            else:
                it = _scan_ext_file(("dsh", p))
                if it[1] is None:
                    had_err = True
                new_ds.append(it)
        ds_part = _assemble_dsh(new_ds)
        if not light and ds_part:
            _attach_ext_packs(ds_part, ds_packs_seq)
        out_ext.extend(ds_part)
        for wsrc in _WHOLE_EXT_SOURCES:
            if wsrc in dirty_whole_srcs:
                raw_part = _scan_one_source(wsrc)
                if raw_part is None:
                    had_err = True
                    out_ext.extend(_cached_whole_src(wsrc))
                else:
                    _EXT_SRC_CACHE[wsrc] = (whole_sigs[wsrc], raw_part)
                    out_ext.extend(dict(s) for s in raw_part)
            else:
                out_ext.extend(_cached_whole_src(wsrc))
        return out_ext, had_err

    if light:
        local = [s for s in (_scan_light_file(p)[1] for p in paths) if s]
        if need_ext:
            external, ext_had_error = _scan_external_incremental()
            if not ext_had_error:
                remember_ext(external)
        return external, local
    for p in paths:
        save_one(p, _scan_existing(p))
    if need_ext:
        if ext_light_reuse is not None:
            external, ext_had_error = ext_light_reuse, False
        else:
            external, ext_had_error = _scan_external_incremental()
        _load_disk_codex_digests(external)
        for s in external:
            if s.get("src") == "codex" and not s.get("digest"):
                dkey_c = _ext_digest_key(s, sig_maps, no_rows, keep_g)
                hit_c = _EXT_DIGEST_CACHE.get(s.get("id") or "") if dkey_c is not None else None
                if hit_c is None or hit_c[0] != dkey_c:
                    dirty_cx_dig_sids.add(s.get("id") or "")
        _attach_ext_digests(external, sig_maps=sig_maps, no_rows=no_rows, keep_g=keep_g)
        _prune_digest_cache(external)
        if not ext_had_error:
            remember_ext(external)
    _persist_deep(paths, external if need_ext else None)
    return external, None


def _hit_positions_fast(text, term, cap=None):
    """块文本命中起点（与 trace_server._hit_positions 逐字同口径），供轻量子进程 worker 用。"""
    low = term.lower()
    if low == term and term.upper() == term:
        hay, needle = text, term
    else:
        hay = text.lower()
        if len(hay) != len(text):
            rx = re.compile(re.escape(term), re.I)
            pos = []
            for m in rx.finditer(text):
                pos.append(m.start())
                if cap and len(pos) >= cap:
                    return pos, True
            return pos, False
        needle = low
    pos = []
    n = len(needle)
    i = 0
    while True:
        i = hay.find(needle, i)
        if i < 0:
            return pos, False
        pos.append(i)
        if cap and len(pos) >= cap:
            return pos, True
        i += n


def _file_may_contain_fast(path, needles, fold, chunk=4 << 20):
    import mmap as _mmap
    try:
        with open(path, "rb") as fh:
            try:
                mm = _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ)
            except (OSError, ValueError):
                mm = None
            if mm is not None:
                try:
                    if not fold:
                        return any(mm.find(n) >= 0 for n in needles)
                    keep = max(len(n) for n in needles) - 1
                    tail = b""
                    for st in range(0, len(mm), chunk):
                        buf = tail + mm[st:st + chunk].lower()
                        if any(n in buf for n in needles):
                            return True
                        tail = buf[-keep:] if keep > 0 else b""
                    return False
                finally:
                    mm.close()
            tail = b""
            keep = max(len(n) for n in needles) - 1
            while True:
                buf_raw = fh.read(chunk)
                if not buf_raw:
                    return False
                buf = tail + (buf_raw.lower() if fold else buf_raw)
                if any(n in buf for n in needles):
                    return True
                tail = buf[-keep:] if keep > 0 else b""
    except OSError:
        return True


def _line_scan_fast(path, needles, fold, chunk=4 << 20):
    """快速扫描候选行：同一行命中一次即跳到下一换行符，避免同词高频行产生海量重复 bisect。"""
    import bisect as _bisect
    import mmap as _mmap
    from array import array
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if not size:
                return None
            mm = _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ)
            try:
                hits = []
                keep = max(len(n) for n in needles) - 1
                if not fold:
                    for n in needles:
                        nlen = len(n)
                        i = mm.find(n)
                        while i >= 0:
                            hits.append(i)
                            nl = mm.find(b"\n", i + nlen)
                            if nl < 0:
                                break
                            i = mm.find(n, nl + 1)
                else:
                    tail = b""
                    for st in range(0, size, chunk):
                        buf = tail + mm[st:st + chunk].lower()
                        base = st - len(tail)
                        for n in needles:
                            nlen = len(n)
                            i = buf.find(n)
                            while i >= 0:
                                hits.append(base + i)
                                nl = buf.find(b"\n", i + nlen)
                                if nl < 0:
                                    break
                                i = buf.find(n, nl + 1)
                        tail = buf[-keep:] if keep > 0 else b""
                if not hits:
                    return array("q"), []
                starts = array("q")
                pos = 0
                while pos < size:
                    starts.append(pos)
                    q = mm.find(b"\n", pos)
                    if q < 0:
                        break
                    pos = q + 1
                lns = sorted({_bisect.bisect_right(starts, h) - 1 for h in hits
                              if 0 <= h < size})
                return starts, [x for x in lns if x >= 0]
            finally:
                mm.close()
    except (OSError, ValueError, IndexError):
        return None


def _scan_mm_hit_lines(mm, size, starts, needles, fold):
    """在已打开的 mmap 与已知 starts 上扫命中行下标，免去第二次文件打开与换行扫描。"""
    import bisect as _bisect
    hits = []
    chunk = 4 * 1024 * 1024
    keep = max(len(n) for n in needles) - 1
    if not fold:
        for n in needles:
            nlen = len(n)
            i = mm.find(n)
            while i >= 0:
                hits.append(i)
                nl = mm.find(b"\n", i + nlen)
                if nl < 0:
                    break
                i = mm.find(n, nl + 1)
    else:
        tail = b""
        for st in range(0, size, chunk):
            buf = tail + mm[st:st + chunk].lower()
            base = st - len(tail)
            for n in needles:
                nlen = len(n)
                i = buf.find(n)
                while i >= 0:
                    hits.append(base + i)
                    nl = buf.find(b"\n", i + nlen)
                    if nl < 0:
                        break
                    i = buf.find(n, nl + 1)
            tail = buf[-keep:] if keep > 0 else b""
    if not hits:
        return []
    lns = sorted({_bisect.bisect_right(starts, h) - 1 for h in hits if 0 <= h < size})
    return [x for x in lns if x >= 0]


def _find_worker(job):
    """轻量子进程 worker：并行执行 /find 块检索（只 import gen_trace，不拖入 trace_server）。"""
    import mmap as _mmap
    from array import array
    items, term, needles, fold, max_hits, max_parts, part_chars, qenc, no_linescan, no_extscan = job
    out = []
    for item in items:
        if len(item) >= 5:
            sid, ws, path, file_hint, pre_pack = item[:5]
        else:
            sid, ws, path, file_hint = item[:4]
            pre_pack = None
        if not path:
            continue
        rows = None
        if "://" not in path:
            if not no_linescan and needles is not None and os.path.exists(path):
                starts = cum = lns = lines = None
                # 快路径：主进程已透传匹配的 LINE_CACHE (starts, cum) -> 单次 mmap 扫命中+过滤 0 块行+解码，
                # 彻底免去 line_prefix 重扫与重复 open/mmap。
                if pre_pack is not None:
                    try:
                        with open(path, "rb") as fh:
                            st = os.fstat(fh.fileno())
                            if st.st_size == 0:
                                rows = []
                            elif st.st_mtime_ns == pre_pack[0] and st.st_size == pre_pack[1]:
                                starts = array("q")
                                starts.frombytes(pre_pack[2])
                                cum = array("i")
                                cum.frombytes(pre_pack[3])
                                mm = _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ)
                                try:
                                    lns = _scan_mm_hit_lines(mm, st.st_size, starts, needles, fold)
                                    if not lns:
                                        rows = []
                                    else:
                                        lines = []
                                        n_cum = len(cum)
                                        n_st = len(starts)
                                        for li in lns:
                                            # 跳过不产出任何 ctx 块的行（如 reasoning/progress/metadata），免去大量 json.loads
                                            if li + 1 < n_cum and cum[li + 1] == cum[li]:
                                                continue
                                            a = starts[li]
                                            b = starts[li + 1] - 1 if li + 1 < n_st else st.st_size
                                            raw = mm[a:b].strip()
                                            if not raw:
                                                continue
                                            try:
                                                d = _loads_bytes(raw)
                                            except (ValueError, UnicodeError):
                                                continue
                                            if isinstance(d, dict):
                                                lines.append((li + 1, d))
                                finally:
                                    mm.close()
                    except (OSError, ValueError):
                        lines = None
                if rows is None and lines is None:
                    # 合并原 3 次 open/mmap（扫命中 + 前缀 + 解码）为单次 mmap
                    try:
                        with open(path, "rb") as fh:
                            size = os.fstat(fh.fileno()).st_size
                            if not size:
                                rows = []
                            else:
                                mm = _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ)
                                try:
                                    starts = array("q")
                                    pos = 0
                                    while pos < size:
                                        starts.append(pos)
                                        q = mm.find(b"\n", pos)
                                        if q < 0:
                                            break
                                        pos = q + 1
                                    lns = _scan_mm_hit_lines(mm, size, starts, needles, fold)
                                    if not lns:
                                        rows = []
                                    else:
                                        upto = lns[-1] + 2
                                        cum = array("i")
                                        total_b = 0
                                        ok_pre = True
                                        n_st = len(starts)
                                        limit_i = min(upto, n_st)
                                        for i in range(limit_i):
                                            s_pos = starts[i]
                                            e_pos = starts[i + 1] - 1 if i + 1 < n_st else size
                                            cum.append(total_b)
                                            nb = _line_blocks(mm, s_pos, e_pos)
                                            if nb is None:
                                                ok_pre = False
                                                break
                                            total_b += nb
                                        if ok_pre and len(cum) > lns[-1]:
                                            lines = []
                                            n_cum = len(cum)
                                            for li in lns:
                                                if li + 1 < n_cum and cum[li + 1] == cum[li]:
                                                    continue
                                                a = starts[li]
                                                b = starts[li + 1] - 1 if li + 1 < n_st else size
                                                raw = mm[a:b].strip()
                                                if not raw:
                                                    continue
                                                try:
                                                    d = _loads_bytes(raw)
                                                except (ValueError, UnicodeError):
                                                    continue
                                                if isinstance(d, dict):
                                                    lines.append((li + 1, d))
                                finally:
                                    mm.close()
                    except (OSError, ValueError, IndexError):
                        lines = None
                if rows is None and lines is not None:
                    if not lines:
                        rows = []
                    else:
                        ctx = build(path, full=True, tokens=False, rows=lines)[0]
                        rows = []
                        seen = {}
                        ok = True
                        for blk in ctx:
                            ln = blk.get("ln") or 0
                            li = ln - 1
                            if li < 0 or li >= len(cum):
                                ok = False
                                break
                            k = seen.get(ln, 0)
                            seen[ln] = k + 1
                            idx = cum[li] + k
                            pos, capped = _hit_positions_fast(blk["t"], term, max_hits)
                            if not pos:
                                continue
                            parts = sorted(set(p // part_chars for p in pos))
                            lo, hi = max(0, pos[0] - 60), min(len(blk["t"]), pos[0] + len(term) + 90)
                            rows.append({
                                "kind": "block", "sid": sid, "ws": ws, "idx": idx,
                                "label": blk["l"], "btype": blk["k"], "chars": blk["n"],
                                "count": len(pos), "capped": capped,
                                "positions": pos[:5], "parts": parts[:max_parts],
                                "parts_total": len(parts), "pos": pos[0],
                                "snippet": blk["t"][lo:hi],
                                "href": "/s/%s/b/%d?part=%d&%s" % (sid, idx, parts[0], qenc),
                            })
                        if not ok:
                            rows = None
        else:
            if (not no_extscan and needles is not None and file_hint
                    and path.startswith("codex://")
                    and os.path.isfile(file_hint)):
                if not no_linescan:
                    from sources import codex as _codex
                    rows = _codex.find_blocks_fast(
                        file_hint, term, needles, fold, max_hits, max_parts,
                        part_chars, qenc, sid, ws, _hit_positions_fast)
                elif (not file_hint.endswith((".zst", ".zstd"))
                      and not _file_may_contain_fast(file_hint, needles, fold)):
                    rows = []
        if rows is None:
            try:
                ctx = build(path, full=True, tokens=False, file_hint=file_hint)[0]
            except Exception:
                continue
            rows = []
            for i, b in enumerate(ctx):
                pos, capped = _hit_positions_fast(b["t"], term, max_hits)
                if not pos:
                    continue
                parts = sorted(set(p // part_chars for p in pos))
                lo, hi = max(0, pos[0] - 60), min(len(b["t"]), pos[0] + len(term) + 90)
                rows.append({
                    "kind": "block", "sid": sid, "ws": ws, "idx": i,
                    "label": b["l"], "btype": b["k"], "chars": b["n"],
                    "count": len(pos), "capped": capped,
                    "positions": pos[:5], "parts": parts[:max_parts],
                    "parts_total": len(parts), "pos": pos[0],
                    "snippet": b["t"][lo:hi],
                    "href": "/s/%s/b/%d?part=%d&%s" % (sid, i, parts[0], qenc),
                })
        if rows:
            out.append((sid, rows))
    return out


def turn_hits(ctx, turns, term, sid, ws):
    """轮次 q 仅供列表展示。按原消息查全文，同一条提问只返回一次。"""
    seen = set()
    for t in turns:
        idx = t.get("idx")
        if idx is not None and idx in seen:
            continue
        if idx is not None:
            seen.add(idx)
        text = ctx[idx]["t"] if idx is not None else t["q"]
        positions, _ = _hit_positions_fast(text, term, 1)
        if not positions:
            continue
        pos = positions[0]
        yield {"kind": "turn", "sid": sid, "ws": ws, "idx": t["i"], "block_idx": idx,
               "label": "轮 %d" % t["i"], "chars": len(text), "pos": pos,
               "snippet": text[max(0, pos-60):pos+len(term)+90],
               "href": "/s/%s/t/%d" % (sid, t["i"])}


def _search_worker_lite(job):
    """轻量子进程 worker：并行执行 /search 全文检索（不 import trace_server）。"""
    from urllib.parse import urlencode
    if len(job) >= 8:
        targets, q, scope, limit, part_chars, stop, cap, ext_spec = job[:8]
    else:
        targets, q, scope, limit, part_chars, stop, cap = job
        ext_spec = None
    hits = []
    qenc = urlencode({"q": q})
    for idx_t, (sid, ws, path, file_hint) in enumerate(targets):
        if stop.is_set():
            break
        if scope in ("all", "blocks") and file_hint:
            st_e, rows_e = "fallback", None
            rem = limit - len(hits)
            want = min(cap, rem) if cap else rem
            if path.startswith("codex://") and ext_spec is not None:
                try:
                    from sources import codex as _codex
                    st_e, rows_e = _codex.search_blocks_early(
                        file_hint, q, ext_spec[0], ext_spec[1], want, _hit_positions_fast)
                except Exception:
                    st_e, rows_e = "fallback", None
            elif path.startswith("antigravity://"):
                try:
                    from sources import antigravity as _agy
                    st_e, rows_e = _agy.search_blocks_early(file_hint, q, want, _hit_positions_fast)
                except Exception:
                    st_e, rows_e = "fallback", None
            if st_e == "empty":
                continue
            if st_e in ("full", "complete") or (
                    st_e == "done" and (scope == "blocks" or path.startswith("codex://"))):
                for cur_idx, btype, label, chars, txt, st_pos in rows_e:
                    lo = max(0, st_pos - 60)
                    hi = min(len(txt), st_pos + len(q) + 90)
                    part = st_pos // part_chars
                    hits.append({"kind": "block", "sid": sid, "ws": ws,
                                 "idx": cur_idx, "label": label, "btype": btype,
                                 "chars": chars, "pos": st_pos, "part": part,
                                 "snippet": txt[lo:hi],
                                 "href": "/s/%s/b/%d?part=%d&%s" % (sid, cur_idx, part, qenc)})
                    if len(hits) >= limit:
                        return hits
                continue
        try:
            ctx, calls, _meta, turns = build(path, full=True, tokens=False, file_hint=file_hint)
        except Exception:
            continue
        start = len(hits)
        if scope in ("all", "blocks"):
            for i, b in enumerate(ctx):
                pos, _cap = _hit_positions_fast(b["t"], q, 1)
                if not pos:
                    continue
                st = pos[0]
                lo, hi = max(0, st - 60), min(len(b["t"]), st + len(q) + 90)
                part = st // part_chars
                hits.append({"kind": "block", "sid": sid, "ws": ws,
                             "idx": i, "label": b["l"], "btype": b["k"],
                             "chars": b["n"], "pos": st, "part": part,
                             "snippet": b["t"][lo:hi],
                             "href": "/s/%s/b/%d?part=%d&%s" % (sid, i, part, qenc)})
                if len(hits) >= limit:
                    return hits
                if cap and len(hits) - start >= cap:
                    break
        if cap and len(hits) - start >= cap:
            continue
        if scope in ("all", "outputs"):
            for seq, c in enumerate(calls):
                for k, o in enumerate(c["out"]):
                    if scope == "all" and o.get("idx") is not None:
                        continue
                    pos, _cap = _hit_positions_fast(o["text"], q, 1)
                    if not pos:
                        continue
                    st = pos[0]
                    lo, hi = max(0, st - 60), min(len(o["text"]), st + len(q) + 90)
                    part = st // part_chars
                    hits.append({"kind": "output", "sid": sid, "ws": ws,
                                 "seq": c["seq"], "label": o["label"] + " · #%d" % c["seq"],
                                 "chars": len(o["text"]), "pos": st, "part": part,
                                 "snippet": o["text"][lo:hi],
                                 "href": "/s/%s/o/%d?seg=%d&part=%d&%s" % (sid, seq + 1, k, part, qenc)})
                    if len(hits) >= limit:
                        return hits
                    if cap and len(hits) - start >= cap:
                        break
                if cap and len(hits) - start >= cap:
                    break          # outputs 是双层循环，只 break 内层会让同一会话继续累加
        if cap and len(hits) - start >= cap:
            continue
        if scope == "turns":
            for hit in turn_hits(ctx, turns, q, sid, ws):
                hits.append(hit)
                if len(hits) >= limit:
                    return hits
                if cap and len(hits) - start >= cap:
                    break
    return hits


def scan_all(force=False, light=False):
    """扫描所有会话，返回索引条目（db 补 cwd/标题，jsonl 补统计）。

    逐文件按 (mtime_ns, size) 增量缓存；全库签名（文件集合 + 各文件签名 +
    db 元数据内容）未变且非 force 时，返回同一个索引列表对象，让 rank_rows /
    model_display_map 等下游缓存继续命中。force=True 供显式刷新使用，强制
    重建列表对象（即使数据未变），从而让下游缓存确定性地失效。
    """
    db = data_dir() / "workbuddy.db"
    db_str = str(db)
    db_key = None
    if not force:
        try:
            st_db = os.stat(db_str)
            try:
                st_wal = os.stat(db_str + "-wal")
                wal_sig = (st_wal.st_mtime_ns, st_wal.st_size)
            except OSError:
                wal_sig = None
            db_key = (db_str, (st_db.st_mtime_ns, st_db.st_size), wal_sig)
        except OSError:
            db_key = None
    if db_key is not None and _WB_META_CACHE["key"] == db_key and _WB_META_CACHE["meta_ok"]:
        meta = _WB_META_CACHE["meta"]
        meta_ok = True
        meta_sig = _WB_META_CACHE["meta_sig"]
    else:
        meta = {}
        meta_ok = True
        try:
            con = sqlite3.connect(db_uri(db), uri=True)
            try:
                for r in con.execute("select id, cwd, title, custom_title, model from sessions"):
                    meta[r[0]] = {"cwd": r[1] or "", "title": r[3] or r[2] or "", "model": r[4] or ""}
            finally:
                con.close()
        except Exception as e:
            meta_ok = False
            print("token-trace: 读取 %s 失败：%s: %s（标题/工作区退回路径兜底；"
                  "模型名与统计来自 jsonl，不受影响）"
                  % (db, type(e).__name__, e), file=sys.stderr)
        # db 元数据也进签名：WAL 模式下标题变更不一定改主库 mtime，用内容签名兜底。
        meta_sig = tuple(sorted((k, v["cwd"], v["title"], v["model"])
                                for k, v in meta.items()))
        if meta_ok and db_key is not None:
            _WB_META_CACHE.update(key=db_key, meta=meta, meta_ok=True, meta_sig=meta_sig)
        elif not meta_ok:
            _WB_META_CACHE.update(key=None, meta={}, meta_ok=False, meta_sig=())

    file_entries = iter_jsonl_with_stat()
    files = [f for f, _ in file_entries]
    file_stats = {}
    local_ws = {}
    changed = []
    if force or not light:
        _LIGHT_FILES.clear()
    light_hits = {}
    no_rows = bool(os.environ.get("TRACE_NO_ROWS"))
    for f, st in file_entries:
        fsig = (st.st_mtime_ns, st.st_size)
        file_stats[f] = st
        # 本地摘要早于 SessionIndex 落盘。读写缓存前就要能按原始工作区判断隐私。
        sid = os.path.basename(f)[:-6]
        local_ws[f] = (meta.get(sid, {}).get("cwd") or
                       os.path.basename(os.path.dirname(f)).replace("-", "/"))
        # 桌面预热与 handoff --here 的 fresh 请求可能连续进入轻索引。
        # 只复用文件解析结果。标题、工作区和可见性仍按本次元数据重建。
        if light:
            prev = _LIGHT_FILES.get(f)
            if prev is not None and prev[0] == fsig:
                light_hits[f] = prev[1]
                continue
        hit = _SCAN_FILES.get(f)
        if hit is None or hit[0] != fsig or hit[1].get("ws") != local_ws[f] or (
                not light and not no_rows and "rows_b" not in hit[1] and not hit[1].get("_priv_stub")):
            changed.append((f, fsig))
    if _IC.enabled() and not force and changed:
        disk_hits = _IC.load_local_many(dict(changed), local_ws)
        if disk_hits:
            still_changed = []
            for f, fsig in changed:
                summ = disk_hits.get(f)
                if summ is not None:
                    if not light and not no_rows and "rows_b" not in summ and not summ.get("_priv_stub"):
                        still_changed.append((f, fsig))
                        continue
                    if no_rows:
                        summ.pop("rows_b", None)
                        summ.pop("rows_c", None)
                        summ.pop("uses", None)
                    _SCAN_FILES[f] = fsig, summ
                else:
                    still_changed.append((f, fsig))
            changed = still_changed
    ext, local = _scan_sources(changed, force, light=light, local_ws=local_ws)
    need_ngrams = []
    if not light and _IC.can_write(explicit=force) and _IC.options().get("save_ngrams"):
        ng_fps = _IC.synced_ngram_fps()
        for f, st in file_stats.items():
            fsig = (st.st_mtime_ns, st.st_size)
            sid = os.path.basename(f)[:-6]
            hit_s = _SCAN_FILES.get(f)
            if hit_s is None or hit_s[1].get("_priv_stub") or _IC.is_private(hit_s[1]):
                continue
            if ng_fps.get(sid) != (repr(fsig), "all"):
                need_ngrams.append((sid, f, fsig))
    if need_ngrams:
        ng_rows = []
        ng_total = sum(x[2][1] for x in need_ngrams)
        ng_par = False
        if len(need_ngrams) >= 4 and ng_total >= 4 * 1024 * 1024 and _can_spawn_pool():
            try:
                import multiprocessing
                from concurrent.futures import ProcessPoolExecutor
                workers = min(4, len(need_ngrams), _cpu_workers())
                if workers >= 2 and not multiprocessing.current_process().daemon:
                    ordered_ng = sorted(need_ngrams, key=lambda x: -x[2][1])
                    chunks = [[] for _ in range(workers)]
                    for idx_ng, item_ng in enumerate(ordered_ng):
                        chunks[idx_ng % workers].append(item_ng)
                    with ProcessPoolExecutor(workers, mp_context=_mp_ctx()) as pool:
                        futs_ng = [pool.submit(_raw_bloom_worker, (ch, True)) for ch in chunks if ch]
                        for fut_ng in futs_ng:
                            ng_rows.extend(fut_ng.result())
                    ng_par = True
            except (ImportError, OSError, RuntimeError):
                ng_par = False
        if not ng_par:
            ng_rows = _raw_bloom_worker((need_ngrams, True))
        ng_entries = []
        for sid, f, fsig, bf, gbytes in ng_rows:
            hit = _SCAN_FILES.get(f)
            if hit is not None and bf:
                hit[1]["bloom"] = bf
                hit[1]["bloom_scope"] = "all"
            if gbytes is not None:
                ng_entries.append((sid, fsig, "all", gbytes))
        if ng_entries:
            _IC.update_ngrams(ng_entries, explicit=force)
    if light:
        # 冷启动快速通道（首页）：只解首页需要的行类型，不写 _SCAN_FILES。
        # 若 _SCAN_FILES 里已有未变更的本地会话，也一并保留，绝不丢会话。
        local_by_path = light_hits
        local_by_path.update((s["path"], s) for s in (local or ()))
        _LIGHT_FILES.clear()
        stats = []
        for f, st in file_stats.items():
            s = local_by_path.get(f)
            sig = st.st_mtime_ns, st.st_size
            if s is not None:
                _LIGHT_FILES[f] = sig, s
            elif f in _SCAN_FILES and _SCAN_FILES[f][0] == sig and _SCAN_FILES[f][1].get("ws") == local_ws[f]:
                s = _SCAN_FILES[f][1]
            if s is not None:
                s["mtime"] = st.st_mtime
                s["source_bytes"] = st.st_size
                stats.append(s)
        stats.extend(ext)
        file_sig = {os.path.basename(f)[:-6]: (st.st_mtime_ns, st.st_size)
                    for f, st in file_stats.items()}
        return SessionIndex(stats, meta, meta_ok, file_sig)
    stats = []
    sig_files = []
    file_sig = {}
    for f, st in file_stats.items():
        mt_ns = st.st_mtime_ns
        sz = st.st_size
        sig_files.append((f, mt_ns, sz))
        file_sig[os.path.basename(f)[:-6]] = (mt_ns, sz)
        if f in _SCAN_FILES:
            s = _SCAN_FILES[f][1]
            s["mtime"] = st.st_mtime
            s["source_bytes"] = sz
            stats.append(s)
    stats.extend(ext)
    sig = meta_ok, meta_sig, tuple(sig_files)

    alive = set(files)
    alive_sids = {os.path.basename(p)[:-6] for p in alive}
    removed_sids = []
    for p in list(_SCAN_FILES):
        if p not in alive:
            _SCAN_FILES.pop(p, None)
            sid = os.path.basename(p)[:-6]
            if sid not in alive_sids:
                removed_sids.append(sid)
    if _IC.enabled():
        if _IC.can_write(explicit=force) and _IC.options().get("save_index"):
            loc_sigs = _IC.cached_local_sigs()
            missing_loc = [
                (p, hit[0], hit[1])
                for p, hit in _SCAN_FILES.items()
                if p in alive and loc_sigs.get(p) != hit[0]
            ]
            has_dead = any(p not in alive for p in loc_sigs)
            if missing_loc or has_dead:
                _IC.save_local_many(missing_loc,
                                    alive_paths=alive if has_dead else None,
                                    explicit=force)
        if removed_sids:
            _IC.drop_sids(removed_sids)

    # 文件签名随索引一起留在对象上：检索缓存按 sid 级比对，只有真的追加过
    # 内容的会话才重扫（SortedDict / 索引重建不再等于缓存整库作废）。
    # bridge 在外部源签名未变时复用同一列表。标题、工作区等变化也要刷新索引。
    if not force and _SCAN_LAST["sig"] == sig and _SCAN_LAST.get("ext") is ext:
        return _SCAN_LAST["out"]

    out = SessionIndex(stats, meta, meta_ok, file_sig)
    _SCAN_LAST.update(sig=sig, ext=ext, out=out)
    return out


def summarize_sessions(stats, meta, meta_ok):
    # 全库展示名投票：不能按会话各自投票，否则同一模型在不同会话里会选出
    # 不同写法，累加到首页又变回多份。这里汇总各文件的局部投票即可。
    all_labels = {}
    for s in stats:
        for key, vs in s["votes"].items():
            dest = all_labels.setdefault(key, {})
            for lab, tok in vs.items():
                dest[lab] = dest.get(lab, 0) + tok

    best = dict((k, max(v, key=v.get)) for k, v in all_labels.items() if v)
    out = []
    seen = {}
    idx_by_sid = {}
    windows_names = {}
    for s in stats:
        sid, f = s["id"], s["path"]
        if sid in seen:
            print("token-trace: 会话 id 重复，后者会覆盖前者：%s / %s" % (seen[sid], f),
                  file=sys.stderr)
        seen[sid] = f
        info = meta.get(sid, {})
        raw_ws = (info.get("cwd") or s.get("ws") or
                  os.path.basename(os.path.dirname(f)).replace("-", "/"))
        # 在生成索引视图时统一展示名，旧磁盘摘要也能生效。原始路径仍用于隐私规则。
        win = events.windows_workspace(raw_ws, s.get("src"))
        ws = windows_names.setdefault(win.casefold(), win) if win else raw_ws
        # 全库统一展示名：一遍直接构造 named / dm_named，省去先深拷贝原始 dict 再整份丢弃。
        named = {}
        for key, token in s["models"].items():
            name = best.get(key, key)
            named[name] = named.get(name, 0) + token
        if named:
            model_name = max(named, key=named.get)
        else:
            raw_m = info.get("model") or ""
            model_name = best.get(canon_model(raw_m), raw_m)
        dm_named = {}
        for d, mm in (s.get("day_models") or {}).items():
            dnm = {}
            for key, token in mm.items():
                name = best.get(key, key)
                dnm[name] = dnm.get(name, 0) + token
            if dnm:
                dm_named[d] = dnm
        dig = s.get("digest")
        if dig:
            # 工作区直到这一步才由 db / 路径推出来，摘要及其嵌套的 cold / top_calls
            # 列表项里的 ws 一并回填，否则 /stats 最贵调用与冷启动表的工作区列全为空。
            dig["ws"] = ws
            for item in dig.get("cold") or ():
                item["ws"] = ws
            for item in dig.get("top_calls") or ():
                item["ws"] = ws
        entry = {
            "path": f, "id": sid,
            "ws": ws,
            "src": s.get("src") or "workbuddy",
            "title": info.get("title") or s["ai"] or "(无标题)",
            "model": model_name,
            "models": named,
            "agent": s["agent"],
            "is_sub": s["is_sub"],
            "root": s["root"],
            "first_ts": s["first_ts"],
            "agent_calls": list(s["agent_calls"]),
            "agent_reqs": list(s["agent_reqs"]),
            "mtime": s["mtime"],
            "source_bytes": s.get("source_bytes", 0),
            "days": dict(s["days"]),            # YYYY-MM-DD -> [输入 token, 调用数]
            "day_models": dm_named,
            "_day_usage": s.get("_day_usage", {}),
            "turns": s["turns"], "calls": s["calls"], "credit": s["credit"],
            "pin": s["pin"], "pout": s["pout"],
            "hit": s["hit"], "miss": s["miss"], "rate": s["rate"],
            "skipped": s["skipped"],
            "meta_ok": meta_ok,
            # 全库统计摘要（/stats 只读这个，不再为此把每个会话的 ctx 拉进内存）。
            # 外部源解析器还没算摘要时就是 None，/stats 会退回现算。
            "digest": dig,
            # /rank 用的块 / 调用行（不背正文）。以前 /rank 逐个 STORE.get
            # 全库重解（23.7 s / 437 MB），现在回退到「索引里没行」的旧会话才现解。
            "rows_b": s.get("rows_b"),
            "rows_c": s.get("rows_c"),
            "uses": s.get("uses"),
            # 外部源主文件路径与 16 KiB Bloom 过滤器（API 输出由 _PUBLIC_SESSION_SKIP 剥离）
            "file": s.get("file"),
            "_rev": s.get("_rev"),
            "bloom": s.get("bloom"),
            "bloom_scope": s.get("bloom_scope"),
        }
        if ws != raw_ws:
            entry["_raw_ws"] = raw_ws
        if s.get("src") == "codex" and s.get("parts", 1) > 1:
            entry["_parts"] = s["parts"]
        lc = s.get("_light_cost")
        if lc is not None:
            entry["_light_cost"] = lc
        # 与 /api/stats、/api/analytics/calls 同口径：逐调用按刊例价汇总。
        # Guardian 默认跳过 digest 时复用 _light_cost；其余无摘要条目才退回按模型占比估算。
        if dig is not None:
            entry["cost"] = dig["cost"]
        elif lc is not None:
            entry["cost"] = lc[0] + lc[1] + lc[2]
        else:
            entry["cost"] = session_cost(entry)
        if sid in idx_by_sid:
            out[idx_by_sid[sid]] = entry
        else:
            idx_by_sid[sid] = len(out)
            out.append(entry)
    out.sort(key=lambda x: (x["ws"], -x["mtime"]))
    return out


def render_index(sessions):
    import time
    groups = {}
    for s in sessions:
        groups.setdefault(s["ws"], []).append(s)
    total_cr = sum(s["credit"] for s in sessions)
    total_calls = sum(s["calls"] for s in sessions)

    blocks = []
    for ws in sorted(groups, key=lambda w: -max(x["mtime"] for x in groups[w])):
        items = groups[ws]
        cards = []
        for s in items:
            t = time.strftime("%m-%d %H:%M", time.localtime(s["mtime"]))
            cards.append(f"""
<a class="sess" href="s-{s['id']}.html">
  <b>{html.escape(s['title'][:60])}</b>
  <span class="meta">{s['turns']} 轮 · {s['calls']} 次调用 · <em>{s['credit']:.1f} 分</em>
    · {s['pin']/1e6:.1f}M in / {s['pout']/1000:.0f}k out</span>
  <span class="when">{t}</span>
</a>""")
        sum_cr = sum(s["credit"] for s in items)
        blocks.append(f"""
<section>
  <h2>{html.escape(ws)} <small>{len(items)} 个会话 · {sum_cr:.1f} 分</small></h2>
  {''.join(cards)}
</section>""")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Token 轨迹索引</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;padding:28px 32px 60px;font:14px/1.65 system-ui,-apple-system,"Noto Sans CJK SC",sans-serif;color:#2C2C2A;background:#fff;max-width:1000px}}
h1{{font-size:20px;font-weight:500;margin:0 0 4px}}
.sub{{color:#5F5E5A;font-size:12px;margin-bottom:26px}}
h2{{font-size:13px;font-weight:500;margin:26px 0 10px;padding-bottom:6px;border-bottom:1px solid #E3E1D9;color:#444441}}
h2 small{{font-weight:400;color:#B4B2A9;font-size:11.5px;margin-left:8px}}
.sess{{display:grid;grid-template-columns:1fr auto;gap:2px 14px;padding:10px 13px;border:1px solid #E3E1D9;border-radius:9px;margin-bottom:6px;text-decoration:none;color:inherit;background:#fff}}
.sess:hover{{border-color:#378ADD;background:#E6F1FB11}}
.sess b{{font-weight:500;font-size:13px;color:#2C2C2A;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.sess .meta{{grid-column:1;font-size:11.5px;color:#5F5E5A}}
.sess .meta em{{color:#854F0B;font-style:normal;font-weight:500}}
.sess .when{{grid-column:2;grid-row:1/span 2;font-size:11.5px;color:#B4B2A9;align-self:center;white-space:nowrap}}
</style>
<h1>Token 轨迹索引</h1>
<div class="sub">{len(sessions)} 个会话 · {len(groups)} 个工作区 · 累计 {total_calls:,} 次调用 · {total_cr:.1f} 分</div>
{''.join(blocks)}
</html>
"""


def main():
    args = []
    out = None
    limit = MAX_CALLS
    it = iter(sys.argv[1:])
    for a in it:
        if a == "-o":
            try:
                out = next(it)
            except StopIteration:
                print("错误：-o 缺少输出路径", file=sys.stderr)
                sys.exit(2)
        elif a == "--all":
            limit = 0
        elif not a.startswith("-"):
            args.append(a)
    base = os.path.dirname(os.path.abspath(__file__))

    if not args:
        outdir = os.path.join(base, "trace")
        os.makedirs(outdir, exist_ok=True)
        sessions = scan_all()
        ok = 0
        for s in sessions:
            try:
                ctx, calls, meta, turns = build(s["path"])
                ctx, calls, turns, dropped = trim(ctx, calls, turns, limit)
                page = render(ctx, calls, meta, turns, s["path"], back="index.html", trimmed=dropped)
                with open(os.path.join(outdir, "s-%s.html" % s["id"]), "w", encoding="utf-8") as fh:
                    fh.write(page)
                ok += 1
            except Exception as e:
                print("  跳过 %s: %s" % (s["id"][:8], e))
        ix = os.path.join(outdir, "index.html")
        with open(ix, "w", encoding="utf-8") as fh:
            fh.write(render_index(sessions))
        print("%d/%d 个会话 -> %s" % (ok, len(sessions), outdir))
        print("索引: %s" % ix)
        return

    src = args[0]
    out = out or os.path.join(base, "token-trace.html")
    ctx, calls, meta, turns = build(src)
    ctx, calls, turns, dropped = trim(ctx, calls, turns, limit)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(render(ctx, calls, meta, turns, src, trimmed=dropped))
    print("%d 次调用 / %d 轮 / %d 个上下文块 -> %s" % (len(calls), len(turns), len(ctx), out))


if __name__ == "__main__":
    main()
