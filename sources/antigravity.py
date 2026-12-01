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
      step_type 15      模型回答，正文在 step_payload.f20.f3
      step_type 132     工具调用，名 / 参数在 step_payload.f5.f4.{f2,f3}
- `annotations/<uuid>.pbtxt`：`title:"..."` 是会话标题（13/14 有）。
- `trajectory_metadata_blob.data`：含 `file:///...` 工作区 URI。

口径边界：`gen_metadata.idx` 与 `step_type=15` 的 idx **并非一一对应**
（实测 1425 条 / 1421 步，交集只有 691），所以逐调用统计只认 `gen_metadata`，
时间戳按共享的 idx 空间从 `steps.metadata` 取（实测覆盖 100%），块数 `ctxN`
按 idx 顺序用二分推进作近似。助手正文与工具调用来自 `steps`，不强行绑定到
某一次调用；`tool` 留空，不宣称精确到单次调用的工具归属。
"""
import bisect
import datetime
import glob
import json
import os
import re
import sqlite3
import time

try:
    from core.text import est_tokens as _est, _ms
except ImportError:
    try:
        from ..core.text import est_tokens as _est, _ms
    except ImportError:
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from core.text import est_tokens as _est, _ms

AG_HOME = os.environ.get("AG_HOME", os.path.expanduser("~/.gemini/antigravity"))
_PREFIX = "antigravity://"
_PARSED = {}          # path -> ((mtime_ns, size), 轻量结果)


def session_files(home=None):
    return sorted(glob.glob(os.path.join(home or AG_HOME, "conversations", "*.db")))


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


def _gen_record(blob):
    f = _proto(blob)
    e = f.get(1)
    if not e or e[0][0] != "b":
        return None
    f1 = _proto(e[0][1])
    f4 = _sub(f1, 4)
    uncached, out, cached = _var(f4, 2), _var(f4, 3), _var(f4, 5)
    return {"model": _str(f1, 19) or "unknown", "pin": uncached + cached,
            "hit": cached, "pout": out, "think": _var(f4, 9),
            "text": _var(f4, 10)}


def _ts_map(con, calls_only=False):
    """idx -> Unix 秒（float）。实测 gen_metadata 全部 idx 都能取到时间。"""
    out = {}
    sql = "select idx, metadata from steps"
    if calls_only:
        sql += " where idx in (select idx from gen_metadata)"
    for idx, meta in con.execute(sql):
        if not meta:
            continue
        p = _proto(bytes(meta))
        e = p.get(1)
        if not e or e[0][0] != "b":
            continue
        t = _proto(e[0][1])
        sec = _var(t, 1)
        if sec:
            out[idx] = sec + _var(t, 2) / 1e9
    return out


def _step_text(pl, fld, sub_fld):
    e = _proto(pl).get(fld)
    if not e or e[0][0] != "b":
        return ""
    return _str(_proto(e[0][1]), sub_fld).strip()


def _tool(pl):
    e = _proto(pl).get(5)
    if not e or e[0][0] != "b":
        return "", ""
    inner = _sub(_proto(e[0][1]), 4)
    return _str(inner, 2), _str(inner, 3)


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


def _block(k, label, txt, c, ts):
    return {"k": k, "l": label, "n": len(txt), "t": txt, "c": c,
            "ts": ts, "e": _est(txt), "src": "antigravity"}


# v2.35.1（2026-11-25）起，AGY 把每次模型调用写进 brain/<sid>/.system_generated/
# logs/transcript_full.jsonl 的 PLANNER_RESPONSE 行，含 token 与真实 UTC 时间。
# 旧会话只有 gen_metadata；新版活跃会话的 gen_metadata 可能停在升级前，
# 必须读 transcript 才能看到升级后的调用。两者是同一批调用，不能叠加。
def _transcript_path(sid, home=None):
    return os.path.join(home or AG_HOME, "brain", sid,
                        ".system_generated", "logs", "transcript_full.jsonl")


def _ts_utc(s):
    """'2026-11-25T02:42:08Z' -> 毫秒时间戳；失败返回 0。"""
    if not s:
        return 0
    try:
        dt = datetime.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
        return int(dt.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000)
    except (ValueError, TypeError, OverflowError):
        return 0


def _transcript_calls(sid, home=None):
    """读新版 transcript 的调用记录。返回 (calls, 文件签名或 None)。"""
    p = _transcript_path(sid, home)
    sig = _file_sig(p)
    if sig is None:
        return [], None
    out = []
    try:
        with open(p, "rb") as f:
            for line in f:
                if b'"input_tokens"' not in line:
                    continue
                try:
                    d = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if d.get("type") != "PLANNER_RESPONSE":
                    continue
                ts = _ts_utc(d.get("created_at"))
                if not ts:
                    continue
                out.append({
                    "idx": int(d.get("step_index") or 0),
                    "pin": int(d.get("input_tokens") or 0)
                           + int(d.get("cache_read_tokens") or 0),
                    "hit": int(d.get("cache_read_tokens") or 0),
                    "pout": int(d.get("output_tokens") or 0),
                    "ts": ts, "model": d.get("model") or "",
                })
    except (OSError, UnicodeError):
        return [], None
    return out, sig


def _step_context(con, ts_map):
    ctx, block_idxs, user_idxs = [], [], []
    for idx, st, payload in con.execute(
            "select idx, step_type, step_payload from steps where step_type in (14,15,132) order by idx"):
        pl = bytes(payload or b"")
        ts = int(ts_map.get(idx, 0) * 1000)
        if st == 14:
            user_idxs.append(idx)
            txt = _step_text(pl, 19, 2)
            kind, label, name = "user", "用户输入", ""
        elif st == 15:
            txt = _step_text(pl, 20, 3)
            kind, label, name = "assistant", "助手回复", ""
        else:
            name, args = _tool(pl)
            txt = args or name
            kind, label = "tool_call", "工具参数 · %s" % (name or "工具")
        if txt:
            ctx.append(_block(kind, label, txt, name[:120], ts))
            block_idxs.append(idx)
    return ctx, block_idxs, user_idxs


def parse(path, keep_ctx=True, home=None):
    """解析单个会话库，返回 {sid, title, cwd, ctx, calls, bad, block_idxs, user_idxs}。"""
    sid = os.path.basename(path)[:-3] if path.endswith(".db") else os.path.basename(path)
    con = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=3)
    try:
        cwd = _workspace(con)
        gen = {}
        bad = 0
        for idx, blob in con.execute("select idx, data from gen_metadata order by idx"):
            try:
                r = _gen_record(bytes(blob or b""))
            except Exception:
                r = None
            if r:
                gen[idx] = r
            else:
                bad += 1

        # 新版 transcript 覆盖全部调用时优先用它：gen_metadata.idx 是调用序号，
        # 不是 step 索引，拿它去 ts_map 查时间会把整段会话压到升级前的那天。
        tr, _ = _transcript_calls(sid, home)
        if keep_ctx:
            ts_map = _ts_map(con)
            ctx, block_idxs, user_idxs = _step_context(con, ts_map)
        else:
            ctx, block_idxs = [], []
            user_idxs = [i for (i,) in con.execute("select idx from steps where step_type=14 order by idx")]
        if len(tr) >= len(gen) and tr:
            # transcript 的 model 常为空（老会话由 gen 写入模型名），按调用
            # 序号从 gen 补齐；只在 transcript 自己有值时才用它的新模型名。
            gmodels = [gen[i]["model"] for i in sorted(gen)]
            for i, row in enumerate(tr):
                if row["model"] in ("", "unknown") and i < len(gmodels):
                    row["model"] = gmodels[i]
            rows = tr
        else:
            if not keep_ctx:
                ts_map = _ts_map(con, calls_only=True)
            rows = [{
                "idx": idx, "pin": r["pin"], "hit": r["hit"],
                "pout": r["pout"], "ts": int(ts_map.get(idx, 0) * 1000),
                "model": r["model"],
            } for idx, r in ((i, gen[i]) for i in sorted(gen))]

        calls = []
        for r in rows:
            idx = r["idx"]
            calls.append({
                "pin": r["pin"], "hit": r["hit"], "pout": r["pout"],
                "ts": r["ts"], "model": r["model"],
                "ctxN": bisect.bisect_right(block_idxs, idx) if keep_ctx else 0,
                "turn": bisect.bisect_right(user_idxs, idx) or 1,
                "tool": "", "seq": len(calls) + 1,
                "vf": 0, "credit": 0, "out": [], "src": "antigravity",
            })
        return {"sid": sid, "title": _title(sid, home), "cwd": cwd, "ctx": ctx,
                "calls": calls, "bad": bad, "block_idxs": block_idxs,
                "user_idxs": user_idxs}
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
                 (path, path + "-wal", _transcript_path(sid, home), _annotation_path(sid, home)))


def _parse_cached(path, key, home=None):
    hit = _PARSED.get(path)
    if hit and hit[0] == key:
        return hit[1]
    r = parse(path, keep_ctx=False, home=home)
    _PARSED[path] = (key, r)
    if len(_PARSED) > 4096:
        live = set(session_files())
        for k in [k for k in _PARSED if k not in live]:
            _PARSED.pop(k, None)
    return r


def _summary(path, r, mtime):
    cs = r["calls"]
    pin = sum(c["pin"] for c in cs)
    hit = sum(c["hit"] for c in cs)
    pout = sum(c["pout"] for c in cs)
    models, days, day_models, turns = {}, {}, {}, set()
    for c in cs:
        m = c["model"]
        models[m] = models.get(m, 0) + c["pin"]
        if c["ts"]:
            d = time.strftime("%Y-%m-%d", time.localtime(c["ts"] / 1000.0))
            b = days.setdefault(d, [0, 0])
            b[0] += c["pin"]
            b[1] += 1
            if m and c["pin"]:
                dm = day_models.setdefault(d, {})
                dm[m] = dm.get(m, 0) + c["pin"]
        turns.add(c["turn"])
    return {
        "path": _PREFIX + r["sid"], "id": "antigravity-" + r["sid"],
        "ai": r["title"], "turns": len(turns), "calls": len(cs),
        "credit": 0, "pin": pin, "pout": pout, "hit": hit,
        "miss": pin - hit, "rate": (hit / pin) if pin else 0,
        "models": models, "votes": {k: {k: v} for k, v in models.items()},
        "days": days, "day_models": day_models, "agent": "Antigravity", "is_sub": 0, "root": "",
        "first_ts": cs[0]["ts"] if cs else 0,
        "agent_calls": [], "agent_reqs": [], "skipped": r["bad"], "meta_ok": True,
        "ws": r["cwd"] or "(未知工作区)", "src": "antigravity",
        "raw_calls": len(cs), "file": path, "mtime": mtime,
    }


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


def build(path):
    """伪路径 antigravity://<sid> → (ctx, calls, meta, turns)。"""
    sid = path.split("://", 1)[1]
    if not re.match(r"^[0-9A-Za-z_-]+$", sid):
        raise ValueError("invalid antigravity session id: " + sid)
    p = os.path.join(AG_HOME, "conversations", sid + ".db")
    r = parse(p, keep_ctx=True)
    cs = r["calls"]
    meta = {"aiTitle": r["title"], "_compactions": [], "_skipped_lines": r["bad"]}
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
