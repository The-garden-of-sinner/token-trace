"""外部源桥接：把 Codex / ZCode / DSH / Antigravity / OpenCode 接进 gen_trace 的 scan_all / build。

对外只暴露两个函数，形状与 gen_trace 内部契约一致：
    scan_external(force=False) -> [会话摘要 dict]
    build(path)                -> (ctx, calls, meta, turns)

会话 id 带平台前缀（codex- / zcode- / dsh- / antigravity- / opencode-），伪路径走 <src>://<sid>，
因此下游（Store / 统计 / 搜索 / 路由）不需要知道数据来自 JSONL 还是 SQLite。

单个源不可用时只跳过该源并打印一行，不影响其他平台与 WorkBuddy 主源。
"""
import bisect
import os

try:                      # 作为包导入（gen_trace / trace_server）
    from . import codex, zcode, dsh, antigravity, opencode
except ImportError:       # 直接运行本文件自测
    import codex
    import zcode
    import dsh
    import antigravity
    import opencode

_CACHE = {"sig": None, "out": []}
_PREFIX = ("codex://", "zcode://", "dsh://", "antigravity://", "opencode://")


def _sqlite_wal_sigs(path):
    out = []
    for suf in ("", "-wal"):
        try:
            st = os.stat(path + suf)
        except OSError:
            continue
        out.append((path + suf, (st.st_mtime_ns, st.st_size)))
    return out


def source_sigs():
    """按平台返回各外部源的文件签名列表，供逐文件 / 逐源增量刷新复用。"""
    cx = codex.session_file_sigs()
    ds = dsh.session_file_sigs()
    ag = antigravity.session_file_sigs()
    zc = _sqlite_wal_sigs(zcode.db_path())
    oc = _sqlite_wal_sigs(opencode.db_path())
    return {"codex": cx, "dsh": ds, "antigravity": ag, "zcode": zc, "opencode": oc}


def _sig(by_src=None):
    """文件集合 + 各文件签名。sqlite 走 WAL，-wal 也必须进签名。"""
    if by_src is None:
        by_src = source_sigs()
    parts = []
    for f, fsig in by_src.get("codex", ()):
        parts.append((f, fsig[0], fsig[1]))
    for f, fsig in by_src.get("dsh", ()):
        parts.append((f, fsig[0], fsig[1]))
    for f, asig in by_src.get("antigravity", ()):
        parts.append((f, asig))
    for f, fsig in by_src.get("zcode", ()):
        parts.append((f, fsig[0], fsig[1]))
    for f, fsig in by_src.get("opencode", ()):
        parts.append((f, fsig[0], fsig[1]))
    return tuple(parts)


def files_of(name):
    """该源可拆到多个子进程的文件列表；不适合拆的返 None。

    codex（73 个 rollout / 170 MB）与 antigravity（数十个独立 sqlite + transcript）
    均适合按文件拆分并行扫描，消除单核长尾。
    """
    if name == "codex":
        return codex.session_files()
    if name == "antigravity":
        return antigravity.session_files()
    if name == "dsh":
        return dsh.session_files()
    return None


def scan_one_file(name, path):
    """子进程：解析该源的单个文件，统一返回 (path, 解析结果) 以兼容并行与增量汇总。"""
    if name == "codex":
        return codex.parse_one(path)
    if name == "antigravity":
        return antigravity.scan_one(path)
    if name == "dsh":
        return path, dsh.scan_one(path)
    raise ValueError("source %s has no per-file scan" % name)


def merge_files(name, items, mtime_map=None):
    """把逐文件结果合并成会话摘要列表（与 scan_source 同口径）。"""
    if name == "codex":
        return codex.merge_parsed(items, mtime_map=mtime_map)
    if name in ("antigravity", "dsh"):
        return [s for _, s in items if s]
    return []


def scan_source(name):
    """只扫一个平台，供索引扫描的进程池并行调用（返回摘要列表）。

    四个源互不依赖、分别是 json / sqlite 作业，串行时以 codex 的 3.9 s 封顶
    （其余源都被它盖住）。拆成独立任务后总时长从 5.3 s 降到约 3.9 s。
    单个源失败只跳过它自己，与 scan_external 的容错口径一致。
    """
    try:
        if name == "codex":
            return codex.scan()
        if name == "zcode":
            con = zcode.connect()
            try:
                return zcode.scan(con)
            finally:
                con.close()
        if name == "dsh":
            return dsh.scan()
        if name == "antigravity":
            return antigravity.scan()
        if name == "opencode":
            con = opencode.connect()
            try:
                return opencode.scan(con)
            finally:
                con.close()
    except Exception as e:
        print("token-trace: %s 源跳过（%s: %s）" % (name, type(e).__name__, e))
    return []


SOURCES = ("codex", "zcode", "dsh", "antigravity", "opencode")


def scan_external(force=False):
    sig = _sig()
    if not force and _CACHE["sig"] == sig:
        return _CACHE["out"]

    out = []
    for name in SOURCES:
        out.extend(scan_source(name))

    _CACHE["sig"] = sig
    _CACHE["out"] = out
    return out


def handles(path):
    return isinstance(path, str) and path.startswith(_PREFIX)


def build(path, file_hint=None, tokens=True, lean=False, bloom=None):
    if path.startswith("codex://"):
        ctx, calls, meta, _ = codex.build(path, file_hint=file_hint, tokens=tokens, lean=lean, bloom=bloom)
    elif path.startswith("zcode://"):
        con = zcode.connect()
        try:
            ctx, calls, meta, _ = zcode.build(con, path.split("://", 1)[1], tokens=tokens, lean=lean, bloom=bloom)
        finally:
            con.close()
    elif path.startswith("dsh://"):
        ctx, calls, meta, _ = dsh.build(path, file_hint=file_hint, tokens=tokens, lean=lean, bloom=bloom)
    elif path.startswith("antigravity://"):
        ctx, calls, meta, _ = antigravity.build(path, tokens=tokens, lean=lean, bloom=bloom)
    elif path.startswith("opencode://"):
        con = opencode.connect()
        try:
            ctx, calls, meta, _ = opencode.build(con, path.split("://", 1)[1], tokens=tokens, lean=lean, bloom=bloom)
        finally:
            con.close()
    else:
        raise KeyError(path)
    return _turn_objects(ctx, calls, meta)


def _turn_objects(ctx, calls, meta):
    """把各源的 turn_id（字符串/整数）统一成 1..N 的轮次对象。

    下游 v_session / turn_brief 用 d["by_turn"].get(t["i"]) 反查调用，
    所以 c["turn"] 必须与 t["i"] 完全对齐，且从 1 开始连续。
    """
    tmap, out = {}, []
    user_blocks = [i for i, b in enumerate(ctx) if b["k"] == "user"]
    for c in calls:
        tid = c.get("turn")
        if tid in (None, ""):
            tid = 1
        t = tmap.get(tid)
        if t is None:
            q = ""
            before = bisect.bisect_left(user_blocks, c.get("ctxN") or 0)
            if before:
                q = " ".join(ctx[user_blocks[before - 1]]["t"].split())[:120]
            pos = user_blocks[before - 1] if before else None
            t = {"i": len(out) + 1, "q": q, "n": 0, "inj": 0, "idx": pos,
                 "ts": ctx[pos].get("ts") if pos is not None else c.get("ts"),
                 "kind": "user", "disp": q}
            tmap[tid] = t
            out.append(t)
        c["turn"] = t["i"]
        t["n"] += 1
    # 对话原文可能比最后一条 usage 更新。未归属的消息也保留用于检索和接续。
    seen = {t["idx"] for t in out}
    for idx in user_blocks:
        if idx not in seen:
            q = " ".join(ctx[idx]["t"].split())[:120]
            out.append({"i": len(out) + 1, "idx": idx, "ts": ctx[idx].get("ts"),
                        "q": q, "n": 0, "inj": 0, "kind": "user", "disp": q})
    return ctx, calls, meta, out


if __name__ == "__main__":
    ss = scan_external(force=True)
    for s in ss:
        print("%-46s %-7s calls=%4d pin=%11s %s"
              % (s["id"][:46], s["src"], s["calls"], format(s["pin"], ","), s["ai"][:22]))
    print("合计 %d 会话 / %d 调用 / pin %s"
          % (len(ss), sum(s["calls"] for s in ss), format(sum(s["pin"] for s in ss), ",")))
    if ss:
        ctx, calls, meta, turns = build(ss[0]["path"])
        print("\n首个会话 build：ctx=%d calls=%d turns=%d title=%s"
              % (len(ctx), len(calls), len(turns), meta.get("aiTitle")))
        for c in calls[:3]:
            print("  seq=%d ctxN=%d pin=%d hit=%d tool=%s"
                  % (c["seq"], c["ctxN"], c["pin"], c["hit"], c["tool"]))
