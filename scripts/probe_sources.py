#!/usr/bin/env python3
"""按数据源统计冷启动解析耗时占比（workbuddy / codex / antigravity / dsh / zcode / opencode）。

做法：在单线程探针进程里 import gen_trace 后，给各「叶子解析函数」套一层计时
（单线程 ⇒ 进程池走 fork，worker 继承包装器），再按服务启动顺序调用：
    scan_all(light=True)     轻索引（首页可用）
    scan_all(force=False)    深索引（digest / rows / bloom）
每次叶子调用把 phase、来源、函数名、耗时追加到临时日志；父进程按来源汇总。
「累计解析」是各 worker 解析时长之和：并行执行时墙钟会小于该累计值。

用法：
    python3 -B scripts/probe_sources.py [--json-out FILE] [--no-deep] [--keep-log]
只读，不修改会话数据，也不启停服务。
"""
import argparse
import collections
import json
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))

TARGETS = (
    "_scan_light_file", "_scan_existing", "_scan_ext_file", "_ext_digest_worker",
    "_scan_one_source", "_scan_codex_deep_file", "_scan_agy_deep_file",
    "_scan_dsh_deep_file", "_raw_bloom_worker",
    "_peek_codex_deep_key", "_peek_codex_sid",
)


def _classify(name, args):
    if name in ("_scan_light_file", "_scan_existing", "_raw_bloom_worker"):
        return "workbuddy"
    if name == "_scan_ext_file":
        job = args[0] if args else ()
        return str(job[0]) if job else "?"
    if name == "_ext_digest_worker":
        s = args[0] if args else {}
        return str(s.get("src") or "?")
    if name == "_scan_one_source":
        return str(args[0]) if args else "?"
    if name in ("_scan_codex_deep_file", "_peek_codex_deep_key", "_peek_codex_sid"):
        return "codex"
    if name == "_scan_agy_deep_file":
        return "antigravity"
    if name == "_scan_dsh_deep_file":
        return "dsh"
    return "?"


def _install(G, log_path):
    """给叶子函数套计时；函数名/qualname 保持原样，使 ProcessPool 能按引用 pickle。"""
    def emit(phase, src, name, dt):
        line = "%s\t%s\t%s\t%.6f\n" % (phase, src, name, dt)
        fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)

    def make(name, fn):
        def wrapped(*a, **kw):
            t = time.perf_counter()
            try:
                return fn(*a, **kw)
            finally:
                try:
                    emit(getattr(G, "_PROBE_PHASE", "?"), _classify(name, a),
                         name, time.perf_counter() - t)
                except Exception:
                    pass
        wrapped.__name__ = name
        wrapped.__qualname__ = name
        wrapped.__module__ = G.__name__
        wrapped.__doc__ = getattr(fn, "__doc__", None)
        return wrapped

    for name in TARGETS:
        fn = getattr(G, name, None)
        if fn is not None:
            setattr(G, name, make(name, fn))


def _sig_bytes(sig):
    """把单个文件签名折成字节数；antigravity 的签名是多个 (mtime, size) 的列表。"""
    if not sig:
        return 0
    if isinstance(sig, (list, tuple)) and sig and isinstance(sig[0], (list, tuple)):
        return sum(_sig_bytes(x) for x in sig)
    try:
        return int(sig[1])
    except (TypeError, ValueError, IndexError):
        return 0


def _data_sizes(G, bridge):
    out = {}
    try:
        sigs = bridge.source_sigs()
    except Exception:
        sigs = {}
    for src in ("codex", "antigravity", "dsh", "zcode", "opencode"):
        n = b = 0
        for item in sigs.get(src) or ():
            n += 1
            b += _sig_bytes(item[1] if len(item) > 1 else None)
        out[src] = (n, b)
    n = b = 0
    try:
        for _f, st in G.iter_jsonl_with_stat():
            n += 1
            b += st.st_size
    except Exception:
        pass
    out["workbuddy"] = (n, b)
    return out


def _read_log(path):
    agg = collections.defaultdict(lambda: {"calls": 0, "sec": 0.0, "funcs": collections.Counter()})
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                if len(parts) != 4:
                    continue
                phase, src, fn, sec = parts
                try:
                    sec = float(sec)
                except ValueError:
                    continue
                rec = agg[(phase, src)]
                rec["calls"] += 1
                rec["sec"] += sec
                rec["funcs"][fn] += 1
    except OSError:
        pass
    return agg


def main(argv=None):
    ap = argparse.ArgumentParser(description="按数据源统计 tt 冷启动解析耗时占比")
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--no-deep", action="store_true", help="只跑轻索引")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--keep-log", action="store_true", help="保留叶子计时日志")
    args = ap.parse_args(argv)

    sys.path.insert(0, args.root)
    os.environ.pop("TRACE_VERBOSE", None)
    import gen_trace as G
    from sources import bridge

    if threading.active_count() != 1:
        print("探针必须在单线程进程运行（否则进程池会用 forkserver，计时包装器不会生效）",
              file=sys.stderr)
        return 2

    fd, log_path = tempfile.mkstemp(prefix="tt-probe-src-", suffix=".log")
    os.close(fd)
    sizes = _data_sizes(G, bridge)
    _install(G, log_path)

    result = {"sizes": {}, "walls": {}, "tables": {}, "sessions": {}}
    print("数据量（扫描前按文件签名统计，workbuddy 为本地 jsonl 目录）：")
    for src in ("workbuddy", "codex", "antigravity", "dsh", "zcode", "opencode"):
        n, b = sizes.get(src, (0, 0))
        result["sizes"][src] = {"files": n, "mb": round(b / 1048576.0, 2)}
        print("  %-12s %4d 个文件  %8.2f MB" % (src, n, b / 1048576.0))

    t0 = time.monotonic()
    G._PROBE_PHASE = "light"
    idx_light = G.scan_all(light=True)
    wall_light = time.monotonic() - t0
    result["walls"]["light"] = round(wall_light, 3)
    result["sessions"]["light"] = len(idx_light)

    wall_deep = None
    if not args.no_deep:
        t0 = time.monotonic()
        G._PROBE_PHASE = "deep"
        idx_deep = G.scan_all(force=False)
        wall_deep = time.monotonic() - t0
        result["walls"]["deep"] = round(wall_deep, 3)
        result["sessions"]["deep"] = len(idx_deep)
    G._PROBE_PHASE = "?"

    agg = _read_log(log_path)
    if args.keep_log:
        print("计时日志：%s" % log_path)
    else:
        try:
            os.unlink(log_path)
        except OSError:
            pass

    for phase, wall in (("light", wall_light), ("deep", wall_deep)):
        if wall is None:
            continue
        rows = [(src, rec) for (ph, src), rec in agg.items() if ph == phase]
        if not rows:
            continue
        rows.sort(key=lambda kv: -kv[1]["sec"])
        total = sum(r["sec"] for _, r in rows)
        print("\n%s索引 墙钟 %.2fs（累计叶子解析 %.2fs；%s 个会话）"
              % ("轻" if phase == "light" else "深", wall, total,
                 len(idx_light) if phase == "light" else result["sessions"].get("deep")))
        print("  %-12s %6s %10s %8s %10s  %s"
              % ("来源", "任务数", "累计解析s", "占比", "均值ms", "入口"))
        table = []
        for src, rec in rows:
            share = rec["sec"] / total if total else 0.0
            entry = {
                "source": src, "calls": rec["calls"], "seconds": round(rec["sec"], 3),
                "share": round(share, 4),
                "mean_ms": round(rec["sec"] * 1000.0 / rec["calls"], 1) if rec["calls"] else None,
                "funcs": dict(rec["funcs"]),
            }
            table.append(entry)
            print("  %-12s %6d %10.2f %7.1f%% %10.1f  %s"
                  % (src, rec["calls"], rec["sec"], share * 100.0,
                     entry["mean_ms"] or 0, ",".join("%s×%d" % kv for kv in rec["funcs"].items())))
        result["tables"][phase] = {"wall_s": round(wall, 3), "leaf_total_s": round(total, 3),
                                   "rows": table}

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=1)
        print("\nJSON -> %s" % args.json_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
