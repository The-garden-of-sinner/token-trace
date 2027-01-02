#!/usr/bin/env python3
"""Antigravity 数据源，只读。

数据：`$AG_HOME/conversations/<uuid>.db`（SQLite，默认 `~/.gemini/antigravity`）。
每个会话一个库，表与 protobuf 字段（由本机 14 个真实会话库实测）：

- `gen_metadata(idx, data)`：每次模型调用一条遥测记录
      f1.f19            模型名
      f1.f4.f2          uncached 输入
      f1.f4.f3          输出
      f1.f4.f5          cached 输入
      f1.f4.f9 / f10    thinking / 正文 token
    `pin = uncached + cached`，`hit = cached`，`pout = 输出`。
- `steps(idx, step_type, metadata, step_payload)`：
      metadata.f1       秒 + 纳秒时间戳，与 gen_metadata.idx 共享索引空间
      step_type 14      用户消息，正文在 step_payload.f19.f2
      step_type 15      模型回答，正文优先取 step_payload.f20.f1，缺省回退 f20.f3，工具调用列表在 step_payload.f20.f7[].f2
      step_type 132     工具调用，名 / 参数在 step_payload.f5.f4.{f2,f3}
- `annotations/<uuid>.pbtxt`：`title:"..."` 是会话标题（13/14 有）。
- `trajectory_metadata_blob.data`：含 `file:///...` 工作区 URI。

口径边界：
- 新版 transcript（`PLANNER_RESPONSE`）自带 `step_index` 与 `tool_calls` 列表，直接归属单次调用的工具名；
- 旧版 SQLite-only 会话通过 `gen_metadata` 内 `last_step_index + 1` 关联 `step_type=15` 的 `f20.f7[].f2` 提取工具名（实测命中率 >99.6%）；
- 确实没有发起工具调用的模型回复 `tool` 留空，下游归入「最终回答」。
"""
import bisect
import calendar
import datetime
import glob
import json
import os
from pathlib import Path
import re
import sqlite3
import time

try:
    from core.text import add_day_usage, est_tokens as _est, _ms, day_key as _day_key
except ImportError:
    try:
        from ..core.text import add_day_usage, est_tokens as _est, _ms, day_key as _day_key
    except ImportError:
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from core.text import add_day_usage, est_tokens as _est, _ms, day_key as _day_key

AG_HOME = os.environ.get("AG_HOME", os.path.expanduser("~/.gemini/antigravity"))
_PREFIX = "antigravity://"
_PARSED = {}          # path -> ((mtime_ns, size), 轻量结果)
_PARSED_PRUNE_AT = 4096
# Antigravity 会在模型名后拼推理档位（如 gemini-4-neon-high / -xhigh、
# claude-sonnet-5-5-medium）。档位只是同一模型的一次调用配置，不是不同模型，
# 解析时统一去掉，会话/首页/明细按基础模型聚合，价格仍按基础模型档位取。
_EFFORT_SUFFIX_RE = re.compile(r"-(?:minimal|low|medium|high|xhigh)$", re.I)


def _base_model(name):
    s = (name or "").strip()
    if not s:
        return ""
    return _EFFORT_SUFFIX_RE.sub("", s) or s


def session_file_sigs(home=None):
    """一次 os.scandir 收集 conversations/*.db 与 *-wal 及 annotations/*.pbtxt 签名，大幅减少 stat 系统调用。"""
    base = home or AG_HOME
    conv_dir = os.path.join(base, "conversations")
    dbs = []
    wals = {}
    try:
        c_it = os.scandir(conv_dir)
    except OSError:
        return []
    with c_it:
        for e in c_it:
            name = e.name
            if name.endswith(".db"):
                try:
                    st = e.stat()
                except OSError:
                    continue
                dbs.append((e.path, name[:-3], (st.st_mtime_ns, st.st_size)))
            elif name.endswith(".db-wal"):
                try:
                    st = e.stat()
                except OSError:
                    continue
                wals[name[:-7]] = (st.st_mtime_ns, st.st_size)
    if not dbs:
        return []
    annots = {}
    ann_dir = os.path.join(base, "annotations")
    try:
        with os.scandir(ann_dir) as a_it:
            for e in a_it:
                if e.name.endswith(".pbtxt"):
                    try:
                        st = e.stat()
                    except OSError:
                        continue
                    annots[e.name[:-6]] = (st.st_mtime_ns, st.st_size)
    except OSError:
        pass
    dbs.sort(key=lambda x: x[0])
    out = []
    for p, sid, db_sig in dbs:
        tr_sig = _file_sig(_transcript_path(sid, home))
        out.append((p, (db_sig, wals.get(sid), tr_sig, _file_sig(_transcript_compact_path(sid, home)), annots.get(sid))))
    return out


def session_files(home=None):
    conv_dir = os.path.join(home or AG_HOME, "conversations")
    out = []
    try:
        with os.scandir(conv_dir) as it:
            for e in it:
                if e.name.endswith(".db"):
                    out.append(e.path)
    except OSError:
        return []
    out.sort()
    return out


# ---------------------------------------------------------------- protobuf
# 只需 varint / 定长 / length-delimited 三种 wire type；截断或损坏数据逐字段跳过，
# 不因一条坏记录丢掉整个会话。
def _dvarint(d, p):
    r = s = 0
    while True:
        b = d[p]
        p += 1
        r |= (b & 0x7f) << s
        s += 7
        if not b & 0x80:
            return r, p


def _proto(d):
    p, out = 0, {}
    while p < len(d):
        try:
            tag, p = _dvarint(d, p)
            wire, fld = tag & 7, tag >> 3
            if not fld:
                break
            if wire == 0:
                v, p = _dvarint(d, p)
                out.setdefault(fld, []).append(("v", v))
            elif wire == 1:
                out.setdefault(fld, []).append(("b", d[p:p + 8]))
                p += 8
            elif wire == 2:
                n, p = _dvarint(d, p)
                if p + n > len(d):
                    break
                out.setdefault(fld, []).append(("b", d[p:p + n]))
                p += n
            elif wire == 5:
                out.setdefault(fld, []).append(("b", d[p:p + 4]))
                p += 4
            else:
                break
        except (IndexError, KeyError, ValueError):
            break
    return out


def _sub(fs, fld):
    e = fs.get(fld)
    return _proto(e[0][1]) if e and e[0][0] == "b" else {}


def _var(fs, fld, default=0):
    e = fs.get(fld)
    return e[0][1] if e and e[0][0] == "v" else default


def _str(fs, fld, default=""):
    e = fs.get(fld)
    if not e or e[0][0] != "b":
        return default
    return e[0][1].decode("utf-8", "replace")


def _proto_pick(d, want):
    """只提取 want 集合里字段的首个值，跳过其余字段且不分配中间 list/tuple。

    与 _proto(d) 取每字段首个元素等价：wire 0 -> ("v", int)，wire 1/2/5 -> ("b", bytes)。
    """
    p, n_d = 0, len(d)
    out = {}
    need = len(want)
    while p < n_d:
        b = d[p]
        p += 1
        if b < 0x80:
            tag = b
        else:
            tag = b & 0x7f
            s = 7
            while p < n_d:
                b = d[p]
                p += 1
                tag |= (b & 0x7f) << s
                if b < 0x80:
                    break
                s += 7
            else:
                break
        wire, fld = tag & 7, tag >> 3
        if not fld:
            break
        if wire == 0:
            if p >= n_d:
                break
            b = d[p]
            p += 1
            if b < 0x80:
                v = b
            else:
                v = b & 0x7f
                s = 7
                while p < n_d:
                    b = d[p]
                    p += 1
                    v |= (b & 0x7f) << s
                    if b < 0x80:
                        break
                    s += 7
                else:
                    break
            if fld in want and fld not in out:
                out[fld] = ("v", v)
                if len(out) == need:
                    break
        elif wire == 2:
            if p >= n_d:
                break
            b = d[p]
            p += 1
            if b < 0x80:
                ln = b
            else:
                ln = b & 0x7f
                s = 7
                while p < n_d:
                    b = d[p]
                    p += 1
                    ln |= (b & 0x7f) << s
                    if b < 0x80:
                        break
                    s += 7
                else:
                    break
            end = p + ln
            if end > n_d:
                break
            if fld in want and fld not in out:
                out[fld] = ("b", d[p:end])
                if len(out) == need:
                    break
            p = end
        elif wire == 1:
            end = p + 8
            if end > n_d:
                break
            if fld in want and fld not in out:
                out[fld] = ("b", d[p:end])
                if len(out) == need:
                    break
            p = end
        elif wire == 5:
            end = p + 4
            if end > n_d:
                break
            if fld in want and fld not in out:
                out[fld] = ("b", d[p:end])
                if len(out) == need:
                    break
            p = end
        else:
            break
    return out


_F1 = frozenset((1,))
_F1_4_19 = frozenset((4, 19))
_F4_USAGE = frozenset((2, 3, 5, 9, 10))
_F_TS = frozenset((1, 2))
_F_5 = frozenset((5,))
_F_4 = frozenset((4,))
_F_2 = frozenset((2,))
_F_2_3 = frozenset((2, 3))
_F_20 = frozenset((20,))
_LAST_STEP_RE = re.compile(rb"last_step_index\x12(.)", re.S)


def _tool_label(names):
    """单次模型调用并行发起多个工具时压成 'tool' 或 'tool×N'（与 Codex/ZCode 同口径）。"""
    clean = [n for n in names if n]
    if not clean:
        return ""
    return clean[0] if len(clean) == 1 else "%s×%d" % (clean[0], len(clean))


def _step15_raw_info(pl, want_text=True):
    """单遍解析 step_type=15 的 f20，返回 (原始工具名列表, 回复正文)。"""
    e20 = _proto_pick(pl, _F_20).get(20)
    if not e20 or e20[0] != "b":
        return [], ""
    d = e20[1]
    p, n_d = 0, len(d)
    f1 = f3 = None
    names = []
    while p < n_d:
        b = d[p]
        p += 1
        if b < 0x80:
            tag = b
        else:
            tag = b & 0x7f
            s = 7
            while p < n_d:
                b = d[p]
                p += 1
                tag |= (b & 0x7f) << s
                if b < 0x80:
                    break
                s += 7
            else:
                break
        wire, fld = tag & 7, tag >> 3
        if not fld:
            break
        if wire == 0:
            while p < n_d and d[p] >= 0x80:
                p += 1
            p += 1
        elif wire == 1:
            p += 8
        elif wire == 5:
            p += 4
        elif wire == 2:
            if p >= n_d:
                break
            b = d[p]
            p += 1
            if b < 0x80:
                ln = b
            else:
                ln = b & 0x7f
                s = 7
                while p < n_d:
                    b = d[p]
                    p += 1
                    ln |= (b & 0x7f) << s
                    if b < 0x80:
                        break
                    s += 7
                else:
                    break
            end = p + ln
            if end > n_d:
                break
            if want_text and fld == 1 and f1 is None:
                f1 = d[p:end].decode("utf-8", "replace").strip()
            elif want_text and fld == 3 and f3 is None:
                f3 = d[p:end].decode("utf-8", "replace").strip()
            elif fld == 7:
                e2 = _proto_pick(d[p:end], _F_2).get(2)
                if e2 and e2[0] == "b":
                    nm = e2[1].decode("utf-8", "replace").strip()
                    if nm:
                        names.append(nm)
            p = end
        else:
            break
    return names, (f1 or f3 or "")


def _step15_info(pl, want_text=True):
    """单遍解析 step_type=15 的 f20，同时提取工具名标签（f7[].f2）与回复正文（f1 或 f3）。"""
    names, txt = _step15_raw_info(pl, want_text=want_text)
    return _tool_label(names), txt


def _step15_tools(pl):
    """提取 step_type=15（PLANNER_RESPONSE）里 f20.f7[].f2 的工具名列表。"""
    return _step15_info(pl, want_text=False)[0]


def _gen_record(blob):
    e = _proto_pick(blob, _F1).get(1)
    if not e or e[0] != "b":
        return None
    f1 = _proto_pick(e[1], _F1_4_19)
    e4 = f1.get(4)
    f4 = _proto_pick(e4[1], _F4_USAGE) if e4 and e4[0] == "b" else {}
    e19 = f1.get(19)
    model = _base_model(e19[1].decode("utf-8", "replace")) if e19 and e19[0] == "b" else ""
    uncached = f4[2][1] if 2 in f4 and f4[2][0] == "v" else 0
    out = f4[3][1] if 3 in f4 and f4[3][0] == "v" else 0
    cached = f4[5][1] if 5 in f4 and f4[5][0] == "v" else 0
    think = f4[9][1] if 9 in f4 and f4[9][0] == "v" else 0
    text = f4[10][1] if 10 in f4 and f4[10][0] == "v" else 0
    m = _LAST_STEP_RE.search(e[1])
    step_idx = None
    if m:
        vlen = m.group(1)[0]
        vraw = e[1][m.end():m.end() + vlen]
        if len(vraw) == vlen and vraw.isdigit():
            step_idx = int(vraw) + 1
    return {"model": model or "unknown", "pin": uncached + cached,
            "hit": cached, "pout": out, "think": think, "text": text,
            "step_idx": step_idx}


def _meta_ts(meta):
    """从单条 steps.metadata protobuf 提取 Unix 秒（float）；无时间戳返回 0。"""
    if not meta:
        return 0
    d = meta if type(meta) is bytes else bytes(meta)
    # 绝大多数 metadata 以 field 1 (tag 0x0a, len < 0x80) 起始：直解 sec/ns 免两次 dict 分配
    if len(d) >= 4 and d[0] == 0x0a:
        ln = d[1]
        end = 2 + ln
        if ln < 0x80 and end <= len(d):
            p = 2
            sec = ns = 0
            ok = True
            while p < end:
                tag = d[p]
                p += 1
                if tag == 0x08:
                    s = 0
                    while p < end:
                        b = d[p]; p += 1
                        sec |= (b & 0x7f) << s
                        if b < 0x80:
                            break
                        s += 7
                elif tag == 0x10:
                    s = 0
                    while p < end:
                        b = d[p]; p += 1
                        ns |= (b & 0x7f) << s
                        if b < 0x80:
                            break
                        s += 7
                else:
                    ok = False
                    break
            if ok and sec:
                return sec + ns / 1e9
    e = _proto_pick(d, _F1).get(1)
    if not e or e[0] != "b":
        return 0
    t = _proto_pick(e[1], _F_TS)
    s1 = t.get(1)
    sec = s1[1] if s1 and s1[0] == "v" else 0
    if not sec:
        return 0
    s2 = t.get(2)
    ns = s2[1] if s2 and s2[0] == "v" else 0
    return sec + ns / 1e9


def _ts_map(con, idxs=None):
    """idx -> Unix 秒（float）。"""
    out = {}
    if idxs is None:
        rows_it = con.execute("select idx, metadata from steps")
    else:
        want = sorted(int(i) for i in idxs if i is not None)
        if not want:
            return out
        rows_it = []
        for off in range(0, len(want), 500):
            chunk = want[off:off + 500]
            qmarks = ",".join("?" * len(chunk))
            rows_it.extend(con.execute(
                "select idx, metadata from steps where idx in (" + qmarks + ")", chunk))
    for idx, meta in rows_it:
        ts_v = _meta_ts(meta)
        if ts_v:
            out[idx] = ts_v
    return out


def _step_text(pl, fld, sub_fld):
    e = _proto_pick(pl, (fld,)).get(fld)
    if not e or e[0] != "b":
        return ""
    s = _proto_pick(e[1], (sub_fld,)).get(sub_fld)
    return s[1].decode("utf-8", "replace").strip() if s and s[0] == "b" else ""


def _tool(pl):
    e = _proto_pick(pl, _F_5).get(5)
    if not e or e[0] != "b":
        return "", ""
    e4 = _proto_pick(e[1], _F_4).get(4)
    if not e4 or e4[0] != "b":
        return "", ""
    inner = _proto_pick(e4[1], _F_2_3)
    s2, s3 = inner.get(2), inner.get(3)
    return (s2[1].decode("utf-8", "replace") if s2 and s2[0] == "b" else "",
            s3[1].decode("utf-8", "replace") if s3 and s3[0] == "b" else "")


def _annotation_path(sid, home=None):
    return os.path.join(home or AG_HOME, "annotations", sid + ".pbtxt")


def _title(sid, home=None):
    try:
        with open(_annotation_path(sid, home), encoding="utf-8", errors="replace") as f:
            m = re.search(r'title\s*:\s*"((?:[^"\\]|\\.)*)"', f.read())
        if m:
            return m.group(1).replace('\\"', '"').replace("\\\\", "\\")[:80]
    except OSError:
        pass
    return sid[:8]


def _workspace(con):
    try:
        row = con.execute("select data from trajectory_metadata_blob where id='main'").fetchone()
        if row and row[0]:
            m = re.search(rb"file:///[^\x00-\x1f\" ]{1,300}", bytes(row[0]))
            if m:
                return m.group(0).decode("utf-8", "replace")[7:]
    except (sqlite3.Error, TypeError):
        pass
    return ""


def _block(k, label, txt, c, ts, tokens=True):
    return {"k": k, "l": label, "n": len(txt), "t": txt, "c": c,
            "ts": ts, "e": _est(txt) if tokens else 0, "src": "antigravity"}


# v2.35.1（2026-11-25）起，AGY 把每次模型调用写进 brain/<sid>/.system_generated/
# logs/transcript_full.jsonl 的 PLANNER_RESPONSE 行，含 token 与真实 UTC 时间。
# 旧会话只有 gen_metadata；新版活跃会话的 gen_metadata 可能停在升级前，
# 必须读 transcript 才能看到升级后的调用。两者是同一批调用，不能叠加。
def _transcript_path(sid, home=None):
    return os.path.join(home or AG_HOME, "brain", sid,
                        ".system_generated", "logs", "transcript_full.jsonl")


def _transcript_compact_path(sid, home=None):
    return os.path.join(home or AG_HOME, "brain", sid,
                        ".system_generated", "logs", "transcript.jsonl")


def _ts_utc(s):
    """'2026-11-25T02:42:08Z' -> 毫秒时间戳；失败返回 0。"""
    if not s:
        return 0
    try:
        if len(s) >= 19 and s[4] == "-" and s[7] == "-" and s[10] == "T" and s[13] == ":" and s[16] == ":":
            return int(calendar.timegm((
                int(s[0:4]), int(s[5:7]), int(s[8:10]),
                int(s[11:13]), int(s[14:16]), int(s[17:19]),
            )) * 1000)
        dt = datetime.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
        return int(dt.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000)
    except (ValueError, TypeError, OverflowError):
        return 0


_JDEC = json.JSONDecoder().decode


def _decode_json_line(raw):
    try:
        return _JDEC(raw.decode("utf-8"))
    except UnicodeDecodeError:
        try:
            return _JDEC(raw.decode("utf-8", "replace"))
        except ValueError:
            return None
    except ValueError:
        return None


def _parse_pr_line(line):
    """解析 transcript 中的 PLANNER_RESPONSE 行，大行优先剥离未使用的 content/thinking 正文。"""
    d = None
    if len(line) > 1024:
        p_c = line.find(b',"content":', 0, 512)
        p_t = line.find(b',"thinking":', 0, 512)
        p_cut = p_c if (p_c > 0 and (p_t < 0 or p_c < p_t)) else p_t
        if p_cut > 0:
            p_tc = line.rfind(b',"tool_calls":[')
            if p_tc > p_cut:
                cand = _decode_json_line(line[:p_cut] + line[p_tc:])
                if isinstance(cand, dict) and cand.get("type") == "PLANNER_RESPONSE" and "input_tokens" in cand:
                    d = cand
            elif p_tc < 0 and line.find(b'"tool_calls"', p_cut) < 0:
                cand = _decode_json_line(line[:p_cut] + b"}")
                if isinstance(cand, dict) and cand.get("type") == "PLANNER_RESPONSE" and "input_tokens" in cand:
                    d = cand
    if d is None:
        d = _decode_json_line(line)
    if not isinstance(d, dict) or d.get("type") != "PLANNER_RESPONSE":
        return None
    ts = _ts_utc(d.get("created_at"))
    if not ts:
        return None
    hit = int(d.get("cache_read_tokens") or 0)
    tcs = d.get("tool_calls")
    names = [tc.get("name") for tc in tcs
             if isinstance(tc, dict) and tc.get("name")] if isinstance(tcs, list) else []
    tool = _tool_label(names)
    row = {
        "idx": int(d.get("step_index") or 0),
        "pin": int(d.get("input_tokens") or 0) + hit,
        "hit": hit,
        "pout": int(d.get("output_tokens") or 0),
        "ts": ts, "model": _base_model(d.get("model") or ""),
        "tool": tool,
    }
    if names:
        row["tools"] = names
    return row


def _transcript_calls(sid, home=None):
    """读新版 transcript 的调用记录。返回 (calls, 文件签名或 None)。"""
    p = _transcript_path(sid, home)
    sig = _file_sig(p)
    if sig is None:
        return [], None
    # 紧凑版 transcript.jsonl 与 transcript_full.jsonl 的 PLANNER_RESPONSE 用量字段完全一致，
    # 且省去未截断的巨型工具输出；Antigravity 同批落盘时 full 常晚 4~8ms 完成刷新，
    # 放宽 100ms 同批落盘窗口（实测 109/109 逐条一致），避免 ~64% 会话白读大文件。
    read_p = p
    cp = _transcript_compact_path(sid, home)
    csig = _file_sig(cp)
    if csig is not None and csig[1] > 0 and csig[1] < sig[1] and csig[0] + 100_000_000 >= sig[0]:
        read_p = cp
    out = []
    parse_pr = _parse_pr_line
    try:
        with open(read_p, "rb") as f:
            for line in f:
                if b'"input_tokens"' not in line or b'"PLANNER_RESPONSE"' not in line:
                    continue
                row = parse_pr(line)
                if row is not None:
                    out.append(row)
    except (OSError, UnicodeError):
        return [], None
    return out, sig


def _acc_generic_line(raw, out, running, statuses, exit_codes):
    if (b'"DONE"' not in raw and b'"RUNNING"' not in raw
            and b'"ERROR"' not in raw and b'"INVALID"' not in raw
            and b'"CANCELED"' not in raw):
        return
    d = _decode_json_line(raw)
    if not isinstance(d, dict) or d.get("type") != "GENERIC" or type(d.get("step_index")) is not int:
        return
    si = d["step_index"]
    status = d.get("status")
    if status in _TERMINAL_STATUSES and isinstance(d.get("content"), str):
        out[si] = _GENERIC_TS_RE.sub("", d["content"])
        running.discard(si)
        if status == "DONE":
            statuses.pop(si, None)
        else:
            statuses[si] = status.lower()
        ec = d.get("exit_code")
        if type(ec) is int:
            exit_codes[si] = ec
        else:
            exit_codes.pop(si, None)
    elif status == "RUNNING" and si not in out:
        running.add(si)


def _transcript_scan(sid, home=None, *, lean=False):
    """单遍扫 transcript_full.jsonl，同时产出 calls 与 generic 工具结果（避免开文件读两遍）。"""
    p = _transcript_path(sid, home)
    sig = _file_sig(p)
    if sig is None:
        return [], None, _generic_entries(sid, home)
    key = (p, sig)
    if not lean and key in _GEN_CACHE:
        tr, _ = _transcript_calls(sid, home)
        return tr, sig, _GEN_CACHE[key]
    calls_out = []
    g_out, running, statuses, exit_codes = {}, set(), {}, {}
    parse_pr = _parse_pr_line
    acc_gen = _acc_generic_line
    try:
        with open(p, "rb") as f:
            for raw in f:
                if b'"PLANNER_RESPONSE"' in raw and b'"input_tokens"' in raw:
                    row = parse_pr(raw)
                    if row is not None:
                        calls_out.append(row)
                elif b'"GENERIC"' in raw:
                    acc_gen(raw, g_out, running, statuses, exit_codes)
    except (OSError, UnicodeError):
        return [], None, ({}, set(), {}, {})
    val = (g_out, running, statuses, exit_codes)
    if not lean:
        if len(_GEN_CACHE) > 512:
            _GEN_CACHE.clear()
        _GEN_CACHE[key] = val
    return calls_out, sig, val


_GEN_CACHE = {}
_GENERIC_TS_RE = re.compile(r"^Created At: \d{4}-\d{2}-\d{2}[^\n]*\n(?:Completed At: \d{4}-\d{2}-\d{2}[^\n]*\n)?")


_TERMINAL_STATUSES = ("DONE", "ERROR", "INVALID", "CANCELED")


def _generic_entries(sid, home=None):
    """从 transcript 读 GENERIC 记录，返回 (result_map, running_set, status_map, exit_code_map)。

    配对终态 DONE 与失败终态 ERROR / INVALID / CANCELED；RUNNING 是尚未结束的中间快照，
    不配对为结果块，只记录为仍在运行。优先读未截断的 transcript_full.jsonl。
    """
    p = _transcript_path(sid, home)
    sig = _file_sig(p)
    if sig is None:
        p = _transcript_compact_path(sid, home)
        sig = _file_sig(p)
    if sig is None:
        return {}, set(), {}, {}
    key = (p, sig)
    if key in _GEN_CACHE:
        return _GEN_CACHE[key]
    out, running, statuses, exit_codes = {}, set(), {}, {}
    try:
        with open(p, "rb") as f:
            for raw in f:
                if b'"GENERIC"' not in raw:
                    continue
                _acc_generic_line(raw, out, running, statuses, exit_codes)
    except OSError:
        return {}, set(), {}, {}
    if len(_GEN_CACHE) > 512:
        _GEN_CACHE.clear()
    val = (out, running, statuses, exit_codes)
    _GEN_CACHE[key] = val
    return val


def _generic_results(sid, home=None):
    return _generic_entries(sid, home)[0]


_DB_TERMINAL_STATUSES = {3: None, 4: "invalid", 6: "canceled", 7: "error"}


def _step_error_text(blob):
    if not blob:
        return ""
    e2 = _proto_pick(bytes(blob), _F_2).get(2)
    return e2[1].decode("utf-8", "replace").strip() if e2 and e2[0] == "b" else ""


def _step_context(con, ts_map, tokens=True, sid=None, home=None, lean=False, bloom=None,
                  s15_names=None, generic_entries=None):
    ctx, block_idxs, user_idxs, s15_tools = [], [], [], {}
    if generic_entries is not None:
        results, running_steps, result_statuses, result_exit_codes = generic_entries
    else:
        results, running_steps, result_statuses, result_exit_codes = (
            _generic_entries(sid, home) if sid else ({}, set(), {}, {})
        )
    inline_ts = ts_map is None
    if inline_ts:
        try:
            rows = con.execute(
                "select idx, step_type, status, "
                "case when step_type=132 and status in (4,6,7) then error_details else null end, "
                "step_payload, metadata from steps "
                "where step_type in (14,15,132) order by idx")
        except sqlite3.OperationalError:
            try:
                rows = con.execute(
                    "select idx, step_type, null, null, step_payload, metadata from steps "
                    "where step_type in (14,15,132) order by idx")
            except sqlite3.OperationalError:
                inline_ts = False
                ts_map = {}
    if not inline_ts:
        try:
            rows = con.execute(
                "select idx, step_type, status, "
                "case when step_type=132 and status in (4,6,7) then error_details else null end, "
                "step_payload, null from steps "
                "where step_type in (14,15,132) order by idx")
        except sqlite3.OperationalError:
            rows = con.execute(
                "select idx, step_type, null, null, step_payload, null from steps "
                "where step_type in (14,15,132) order by idx")
    for idx, st, db_status, err_details, payload, meta_blob in rows:
        pl = bytes(payload or b"")
        ts = int((_meta_ts(meta_blob) if inline_ts else ts_map.get(idx, 0)) * 1000)
        if st == 14:
            user_idxs.append(idx)
            txt = _step_text(pl, 19, 2)
            kind, label, name = "user", "用户输入", ""
        elif st == 15:
            names_15, txt = _step15_raw_info(pl)
            s15_tools[idx] = _tool_label(names_15)
            if s15_names is not None and names_15:
                s15_names[idx] = names_15
            kind, label, name = "assistant", "助手回复", ""
        else:
            name, args = _tool(pl)
            txt = args or name
            kind, label = "tool_call", "工具参数 · %s" % (name or "工具")
        if txt:
            if bloom is not None:
                bloom.add(txt)
            blk = _block(kind, label, "" if lean else txt, "", ts, tokens=tokens)
            if lean:
                blk["n"] = len(txt)
                blk["e"] = _est(txt) if tokens else 0
            ctx.append(blk)
            if name:
                ctx[-1]["tool"] = name
                if name == "run_command" and args and not args.lstrip().startswith("{"):
                    ctx[-1]["c"] = args[:120] if lean else args
            block_idxs.append(idx)
            if st == 132 and idx in results:
                req_idx = len(ctx) - 1
                ctx[-1]["result_idx"] = len(ctx)
                rtxt = results[idx]
                if bloom is not None and rtxt:
                    bloom.add(rtxt)
                rblk = _block("tool_result", "工具结果", "" if lean else rtxt, "", ts, tokens=tokens)
                if lean:
                    rblk["n"] = len(rtxt)
                    rblk["e"] = _est(rtxt) if tokens else 0
                rblk["request_idx"] = req_idx
                rblk["link_basis"] = "id"
                db_fail = _DB_TERMINAL_STATUSES.get(db_status)
                if idx in result_statuses:
                    rblk["tool_status"] = result_statuses[idx]
                elif db_fail:
                    rblk["tool_status"] = db_fail
                if idx in result_exit_codes:
                    rblk["exit_code"] = result_exit_codes[idx]
                if name:
                    rblk["tool"] = name
                ctx.append(rblk)
                # 与 ctx 保持等长同步，block_idxs 的下标仍直接对应 ctx 下标。
                block_idxs.append(idx)
            elif st == 132 and db_status in (4, 6, 7):
                # transcript 停在 RUNNING 或缺失终态，但 SQLite 已落终态失败/取消时补回结果块。
                req_idx = len(ctx) - 1
                ctx[-1]["result_idx"] = len(ctx)
                err_txt = _step_error_text(err_details)
                if bloom is not None and err_txt:
                    bloom.add(err_txt)
                rblk = _block("tool_result", "工具结果", "" if lean else err_txt, "", ts, tokens=tokens)
                if lean:
                    rblk["n"] = len(err_txt)
                    rblk["e"] = _est(err_txt) if tokens else 0
                rblk["request_idx"] = req_idx
                rblk["link_basis"] = "id"
                rblk["tool_status"] = _DB_TERMINAL_STATUSES[db_status]
                if name:
                    rblk["tool"] = name
                ctx.append(rblk)
                block_idxs.append(idx)
            elif st == 132 and idx in running_steps and db_status != 3:
                ctx[-1]["running_result"] = True
    return ctx, block_idxs, user_idxs, s15_tools


def _s15_tools(con, idxs=None):
    """只收集 step_type=15 的工具名，不建块（索引 / 摘要路径用）。

    详情路径由 _step_context 顺带产出同一张表；索引路径不建 ctx，但旧库会话
    的工具名只能从 steps 里取，少了这一步它们的每次调用都会记成「最终回答」，
    /tools 与 /api/analytics 的工具分布因此偏斜。传入 idxs 时仅查询缺失工具名的行。
    """
    out = {}
    if idxs is None:
        for idx, payload in con.execute(
                "select idx, step_payload from steps where step_type=15 order by idx"):
            out[idx] = _step15_tools(bytes(payload or b""))
        return out
    wanted = sorted(set(idxs))
    for off in range(0, len(wanted), 500):
        chunk = wanted[off:off + 500]
        ph = ",".join("?" * len(chunk))
        for idx, payload in con.execute(
                "select idx, step_payload from steps where step_type=15 and idx in (%s)" % ph,
                chunk):
            out[idx] = _step15_tools(bytes(payload or b""))
    return out


def _ro_uri(path):
    """生成跨平台 SQLite 只读 URI（兼容 Windows 盘符、反斜杠与空格/特殊字符）。"""
    return Path(path).resolve().as_uri() + "?mode=ro"


_COMPACT_MIN_PREV_PIN = 80000
_COMPACT_MIN_DROP = 50000
_COMPACT_MAX_RATIO = 0.55
_MANUAL_COMPACT_MIN_DROP = 10000
_MANUAL_COMPACT_MAX_RATIO = 0.8


def _is_manual_compact(text):
    s = (text or "").strip()
    return s == "/compact" or s.startswith(("/compact ", "/compact\n", "/compact\t"))


def _detect_compactions(ctx, calls):
    """从 /compact 用户指令或同模型 pin 骤降推断压缩边界，并原地回填 vf 与 reset_before。"""
    n_ctx = len(ctx)
    compactions = []
    vf = 0
    prev_billed = None
    for c in calls:
        if vf:
            c["vf"] = vf
        if not c["pin"]:
            continue
        if prev_billed is not None:
            p = prev_billed
            lo = max(0, min(p["ctxN"], n_ctx))
            hi = max(lo, min(c["ctxN"], n_ctx))
            manual_idx = next(
                (j for j in range(lo, hi)
                 if ctx[j]["k"] == "user" and _is_manual_compact(ctx[j]["t"])),
                None,
            )
            drop = p["pin"] - c["pin"]
            same_or_unknown_model = (not c["model"] or not p["model"] or c["model"] == p["model"])
            is_auto_drop = (
                same_or_unknown_model
                and p["pin"] >= _COMPACT_MIN_PREV_PIN
                and drop >= _COMPACT_MIN_DROP
                and c["pin"] < p["pin"] * _COMPACT_MAX_RATIO
            )
            is_manual_drop = (
                manual_idx is not None
                and drop >= _MANUAL_COMPACT_MIN_DROP
                and c["pin"] < p["pin"] * _MANUAL_COMPACT_MAX_RATIO
            )
            if is_manual_drop or is_auto_drop:
                at = manual_idx if manual_idx is not None else lo
                if not compactions or at > compactions[-1]["at"]:
                    vf = at
                    c["vf"] = vf
                    c["reset_before"] = True
                    compactions.append({
                        "at": at,
                        "ts": c["ts"],
                        "kind": "manual_compact" if manual_idx is not None else "pin_drop",
                        "chars": 0,
                        "is_summary": False,
                        "before_seq": p["seq"],
                        "inferred": True,
                    })
        prev_billed = c
    return compactions


def parse(path, keep_ctx=True, home=None, tokens=True, lean=False, bloom=None):
    """解析单个会话库，返回 {sid, title, cwd, ctx, calls, bad, block_idxs, user_idxs}。"""
    sid = os.path.basename(path)[:-3] if path.endswith(".db") else os.path.basename(path)
    con = sqlite3.connect(_ro_uri(path), uri=True, timeout=3)
    try:
        cwd = _workspace(con)
        # 新版 transcript 覆盖全部调用时优先用它：gen_metadata.idx 是调用序号，
        # 不是 step 索引，拿它去 ts_map 查时间会把整段会话压到升级前的那天。
        # 先走 COUNT(*) + transcript 模型完整性检查，命中时省去全部 gen_metadata
        # blob 的读取与 protobuf 解码。
        if keep_ctx:
            tr, _, gen_entries = _transcript_scan(sid, home, lean=lean)
        else:
            tr, _ = _transcript_calls(sid, home)
            gen_entries = None
        gen = {}
        bad = 0
        if tr and all(r["model"] not in ("", "unknown") for r in tr):
            gen_cnt = con.execute("select count(*) from gen_metadata").fetchone()[0]
            if len(tr) >= gen_cnt:
                use_tr = True
            else:
                use_tr = None
        else:
            use_tr = None
        if use_tr is None:
            for idx, blob in con.execute("select idx, data from gen_metadata order by idx"):
                try:
                    r = _gen_record(bytes(blob or b""))
                except Exception:
                    r = None
                if r:
                    gen[idx] = r
                else:
                    bad += 1
            use_tr = bool(tr) and len(tr) >= len(gen)
        s15_names = {}
        if keep_ctx:
            ts_map = None if use_tr else _ts_map(con)
            ctx, block_idxs, user_idxs, s15_tools = _step_context(
                con, ts_map, tokens=tokens, sid=sid, home=home, lean=lean, bloom=bloom,
                s15_names=s15_names, generic_entries=gen_entries)
        else:
            ctx, block_idxs = [], []
            user_idxs = [i for (i,) in con.execute("select idx from steps where step_type=14 order by idx")]
            # transcript 自带 tool_calls 时无需补扫；走 transcript 且仅部分行缺名时
            # 只按缺名 idx 补读对应的 step_type=15，避免把整库 protobuf 全解一遍。
            if use_tr:
                missing_idxs = [r["idx"] for r in tr if not r.get("tool")]
                s15_tools = _s15_tools(con, idxs=missing_idxs) if missing_idxs else {}
            else:
                s15_tools = _s15_tools(con)
        if use_tr:
            # transcript 的 model 常为空（老会话由 gen 写入模型名），按调用
            # 序号从 gen 补齐；只在 transcript 自己有值时才用它的新模型名。
            gmodels = [gen[i]["model"] for i in sorted(gen)]
            for i, row in enumerate(tr):
                if row["model"] in ("", "unknown") and i < len(gmodels):
                    row["model"] = gmodels[i]
                if not row.get("tool") and row["idx"] in s15_tools:
                    row["tool"] = s15_tools[row["idx"]]
                if not row.get("tools") and row["idx"] in s15_names:
                    row["tools"] = list(s15_names[row["idx"]])
            rows = tr
        else:
            if not keep_ctx:
                want_idxs = set(gen)
                for r in gen.values():
                    if r.get("step_idx") is not None:
                        want_idxs.add(r["step_idx"])
                ts_map = _ts_map(con, idxs=want_idxs)
            rows = []
            for idx in sorted(gen):
                r = gen[idx]
                si = r.get("step_idx")
                has_si = si is not None and si in s15_tools
                tool_key = si if has_si else idx
                tool = s15_tools.get(tool_key, "")
                ts_sec = ts_map.get(si, 0) if (si is not None and si in ts_map) else ts_map.get(idx, 0)
                item = {
                    "idx": si if has_si else idx, "step_idx": si if has_si else None,
                    "pin": r["pin"], "hit": r["hit"], "pout": r["pout"],
                    "ts": int(ts_sec * 1000),
                    "model": r["model"], "tool": tool,
                }
                if tool_key in s15_names:
                    item["tools"] = list(s15_names[tool_key])
                rows.append(item)

        calls = []
        for r in rows:
            idx = r["idx"]
            call = {
                "pin": r["pin"], "hit": r["hit"], "pout": r["pout"],
                "ts": r["ts"], "model": r["model"],
                "ctxN": bisect.bisect_right(block_idxs, idx) if keep_ctx else 0,
                "turn": bisect.bisect_right(user_idxs, idx) or 1,
                "tool": r.get("tool") or "", "seq": len(calls) + 1,
                "vf": 0, "credit": 0, "out": [], "src": "antigravity",
            }
            if r.get("tools"):
                call["tools"] = list(r["tools"])
            calls.append(call)
            if keep_ctx and (use_tr or r.get("step_idx") is not None):
                j = bisect.bisect_left(block_idxs, idx)
                if j < len(ctx) and block_idxs[j] == idx and ctx[j]["k"] in ("assistant", "tool_call"):
                    ctx[j]["seq"] = len(calls)
                    if ctx[j]["k"] == "assistant":
                        calls[-1]["out"] = [{"kind": "assistant", "label": "回答",
                                             "idx": j, "text": ctx[j]["t"]}]
        compactions = []
        if keep_ctx:
            compactions = _detect_compactions(ctx, calls)
            # 仅有预告的工具时，正文也只是进度。transcript 和 steps 任一来源都可阻断。
            tool_steps = {r["idx"] for r in rows if r.get("tool")}
            for i, step in enumerate(block_idxs):
                if ctx[i]["k"] == "assistant" and (step in tool_steps or s15_tools.get(step)):
                    ctx[i]["_wait_unsafe"] = True
        return {"sid": sid, "title": _title(sid, home), "cwd": cwd, "ctx": ctx,
                "calls": calls, "bad": bad, "block_idxs": block_idxs,
                "user_idxs": user_idxs, "compactions": compactions}
    finally:
        con.close()


def _file_sig(path):
    """(mtime_ns, size)；Antigravity 用 WAL，活跃会话的新增全在 -wal 里。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def session_signature(path, home=None):
    """内外两层索引共用这组 stat；缓存命中时无需读取 transcript 正文。"""
    sid = os.path.splitext(os.path.basename(path))[0]
    return tuple(_file_sig(p) for p in
                 (path, path + "-wal", _transcript_path(sid, home),
                  _transcript_compact_path(sid, home), _annotation_path(sid, home)))


def _parse_cached(path, key, home=None):
    global _PARSED_PRUNE_AT
    hit = _PARSED.get(path)
    if hit and hit[0] == key:
        return hit[1]
    r = parse(path, keep_ctx=False, home=home)
    _PARSED[path] = (key, r)
    if len(_PARSED) > _PARSED_PRUNE_AT:
        live = set(session_files())
        for k in [k for k in _PARSED if k not in live]:
            _PARSED.pop(k, None)
        _PARSED_PRUNE_AT = max(4096, len(_PARSED) * 2)
    return r


def _summary(path, r, mtime):
    cs = r["calls"]
    billed = [c for c in cs if c["pin"]]
    pin = sum(c["pin"] for c in billed)
    hit = sum(c["hit"] for c in billed)
    pout = sum(c["pout"] for c in billed)
    models, days, day_models, daily, turns = {}, {}, {}, {}, set()
    for c in billed:
        m = c["model"]
        if m:
            models[m] = models.get(m, 0) + c["pin"]
        add_day_usage(days, day_models, daily, _day_key(c["ts"]), m, c["pin"], c["hit"], c["pout"])
        turns.add(c["turn"])
    return {
        "path": _PREFIX + r["sid"], "id": "antigravity-" + r["sid"],
        "ai": r["title"], "turns": len(turns), "calls": len(billed),
        "credit": 0, "pin": pin, "pout": pout, "hit": hit,
        "miss": pin - hit, "rate": (hit / pin) if pin else 0,
        "models": models, "votes": {k: {k: v} for k, v in models.items()},
        "days": days, "day_models": day_models, "_day_usage": daily, "agent": "Antigravity", "is_sub": 0, "root": "",
        "first_ts": cs[0]["ts"] if cs else 0,
        "agent_calls": [], "agent_reqs": [], "skipped": r["bad"], "meta_ok": True,
        "ws": r["cwd"] or "(未知工作区)", "src": "antigravity",
        "raw_calls": len(cs), "file": path, "mtime": mtime,
    }


def search_blocks_early(db_path, term, max_rows, hit_fn):
    """Antigravity SQLite 的流式早停块检索：只读 steps，跳过 gen_metadata 与 transcript。"""
    if not db_path or not term or not os.path.isfile(db_path):
        return "fallback", None
    try:
        con = sqlite3.connect(_ro_uri(db_path), uri=True, timeout=3)
    except sqlite3.Error:
        return "fallback", None
    try:
        rows = []
        may_have_turn = False
        blk_idx = 0
        _sid = os.path.splitext(os.path.basename(db_path))[0]
        _home = os.path.dirname(os.path.dirname(os.path.abspath(db_path)))
        results = _generic_results(_sid, _home)
        try:
            step_rows = con.execute(
                "select idx, step_type, status, error_details, step_payload from steps "
                "where step_type in (14,15,132) order by idx")
        except sqlite3.OperationalError:
            step_rows = con.execute(
                "select idx, step_type, null, null, step_payload from steps "
                "where step_type in (14,15,132) order by idx")
        for _idx, st, db_status, err_details, payload in step_rows:
            pl = bytes(payload or b"")
            if st == 14:
                txt = _step_text(pl, 19, 2)
                kind, label = "user", "用户输入"
            elif st == 15:
                txt = _step15_info(pl)[1]
                kind, label = "assistant", "助手回复"
            else:
                name, args = _tool(pl)
                txt = args or name
                kind, label = "tool_call", "工具参数 · %s" % (name or "工具")
            if not txt:
                continue
            cur_idx = blk_idx
            blk_idx += 1
            mpos, _ = hit_fn(txt, term, 1)
            if st == 14 and not may_have_turn and (mpos or " " in term):
                # turn["q"] 来自 bridge._turn_objects 的前 120 字符（空白折叠）：
                # 精确核对前 120 字避免长 prompt 后段命中误触发整库回退。
                if hit_fn(" ".join(txt.split())[:120], term, 1)[0]:
                    may_have_turn = True
            if mpos:
                rows.append((cur_idx, kind, label, len(txt), txt, mpos[0]))
                if max_rows and len(rows) >= max_rows:
                    return "full", rows
            if st == 132 and (_idx in results or db_status in (4, 6, 7)):
                rtxt = results[_idx] if _idx in results else _step_error_text(err_details)
                cur_ridx = blk_idx
                blk_idx += 1
                if rtxt:
                    mpos_r, _ = hit_fn(rtxt, term, 1)
                    if mpos_r:
                        rows.append((cur_ridx, "tool_result", "工具结果", len(rtxt), rtxt, mpos_r[0]))
                        if max_rows and len(rows) >= max_rows:
                            return "full", rows
        if not rows and not may_have_turn:
            return "empty", []
        if not may_have_turn:
            return "complete", rows
        return "done", rows
    except sqlite3.Error:
        return "fallback", None
    finally:
        con.close()


def scan_one(path, home=None):
    """子进程单文件扫描：解析单个 Antigravity 会话库并返回摘要字典（可 pickle）。"""
    try:
        signature = session_signature(path, home)
        if signature[0] is None:
            return path, None
        r = parse(path, keep_ctx=False, home=home)
        mt = max(st[0] for st in signature if st is not None) / 1e9
        return path, _summary(path, r, mt)
    except (OSError, sqlite3.Error):
        return path, None


def scan(home=None):
    out = []
    for p in session_files(home):
        try:
            signature = session_signature(p, home)
            if signature[0] is None:
                continue
            r = _parse_cached(p, signature, home)
            mt = max(st[0] for st in signature if st is not None) / 1e9
        except (OSError, sqlite3.Error) as e:
            print("token-trace: 跳过 %s（%s: %s）" % (p, type(e).__name__, e))
            continue
        out.append(_summary(p, r, mt))
    return out


def build(path, tokens=True, lean=False, bloom=None):
    """伪路径 antigravity://<sid> → (ctx, calls, meta, turns)。"""
    sid = path.split("://", 1)[1]
    if not re.fullmatch(r"[0-9A-Za-z_-]+", sid):
        raise ValueError("invalid antigravity session id: " + sid)
    p = os.path.join(AG_HOME, "conversations", sid + ".db")
    r = parse(p, keep_ctx=True, tokens=tokens, lean=lean, bloom=bloom)
    cs = r["calls"]
    meta = {"aiTitle": r["title"], "_compactions": r.get("compactions", []), "_skipped_lines": r["bad"]}
    blocked = [i for i, b in enumerate(r["ctx"]) if b.pop("_wait_unsafe", False)]
    if blocked:
        meta["_wait_blocked"] = blocked
    return r["ctx"], cs, meta, sorted({c["turn"] for c in cs if c["turn"]})


if __name__ == "__main__":
    ss = scan()
    print("会话 %d  调用 %d  pin %s  hit %s  pout %s" %
          (len(ss), sum(s["calls"] for s in ss),
           format(sum(s["pin"] for s in ss), ","),
           format(sum(s["hit"] for s in ss), ","),
           format(sum(s["pout"] for s in ss), ",")))
    for s in ss[:5]:
        print("  %-40s calls=%4d pin=%12s %s" %
              (s["id"][:40], s["calls"], format(s["pin"], ","), s["ai"][:26]))
    if ss:
        ctx, calls, meta, turns = build(ss[0]["path"])
        print("\n首个会话 build：ctx=%d calls=%d turns=%d title=%s" %
              (len(ctx), len(calls), len(turns), meta["aiTitle"]))
        print("前 3 次调用：", [(c["seq"], c["ctxN"], c["model"], c["pin"])
                              for c in calls[:3]])
