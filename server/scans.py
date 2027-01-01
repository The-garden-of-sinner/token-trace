"""跨会话分析只并行读取已选中的冷会话，按原顺序交回结果。"""
from contextlib import contextmanager
from contextvars import ContextVar
import os
import threading

from core import memory


_POOL_SLOT = threading.Lock()
_MIB = 1024 * 1024
PROGRESS = ContextVar("scan_progress", default=None)


def tracked(items):
    """只在请求线程报告数量。断开连接时抛出异常，由进程池的 finally 收回任务。"""
    update = PROGRESS.get()
    if update is None:
        yield from items
        return
    total = len(items)
    update(0, total)
    for done, item in enumerate(items, 1):
        yield item
        update(done, total)


def _size(s):
    if s.get("source_bytes"):
        return s["source_bytes"]
    rev = s.get("_rev") or ()
    if len(rev) > 2 and rev[2]:
        if rev[0] == "antigravity":
            return sum(item[1] for item in rev[2] if item)
        if rev[0] in ("codex", "dsh"):
            return rev[2][1]
    return 0


def _src(s):
    src = s.get("src")
    if src:
        return src
    rev = s.get("_rev") or ()
    if rev and isinstance(rev[0], str):
        return rev[0]
    return ""


def _is_compressed(s):
    found = False
    for key in ("file", "path"):
        val = s.get(key)
        if isinstance(val, str) and val:
            found = True
            if val.endswith((".zst", ".zstd")):
                return True
    return False if found else _src(s) == "dsh"


def _weight(s):
    """LPT 估算耗时权重（沿用 gen_trace 口径：AGY≈1×，JSONL≈3×，.zst/.zstd≈9×）。"""
    sz = max(0, _size(s))
    if _is_compressed(s):
        return sz * 9
    if _src(s) == "antigravity":
        return sz
    return sz * 3


def _worker_mem_mb(s, sz):
    """按来源估算单 worker 内存占用（MiB）；keep_outputs=False 下 Codex .jsonl 明显低于 .zst / WorkBuddy。"""
    mb = max(0, sz) / _MIB
    if not _is_compressed(s) and _src(s) == "codex":
        mult = 1.2
    else:
        mult = 3.0
    return 64.0 + mult * mb


def _workers(g, jobs):
    if len(jobs) < 4 or not g._can_spawn_pool():
        return 0
    sizes = [_size(s) for s in jobs]
    size = sum(sizes)
    if size < (48 if os.name == "nt" else 24) * _MIB:
        return 0
    import multiprocessing
    if multiprocessing.current_process().daemon:
        return 0
    avail = memory.live_available_mb()
    if avail is None or avail < 1024:
        return 0
    # 留出桌面和主服务使用的核。超大文件和低内存机器上压低并发。
    worker_mb = max(_worker_mem_mb(s, sz) for s, sz in zip(jobs, sizes))
    count = min(4, g._cpu_workers() - 1, max(2, size // (24 * _MIB)),
                int(avail / 3 / worker_mb))
    return count if count > 1 else 0


def _read(analyze, s, options, tokens):
    import gen_trace as g
    values = g.build(s["path"], full=True, tokens=tokens, file_hint=s.get("file"), keep_outputs=False)
    return analyze(s, values, options)


@contextmanager
def prefetch(host, sessions, analyze, options, *, cache="", tokens=False):
    """调用方依次取值。worker 只拿解析所需的文件标识，不拷贝主索引、详情或权限对象。"""
    jobs = [s for s in sessions if (s.get("path") and not host.STORE.is_cached(s["id"])
            and not (cache and host.STORE.has_metrics(s, cache, options)))]
    count = _workers(host.G, jobs)
    if not count or not _POOL_SLOT.acquire(blocking=False):
        yield lambda s, local: local()
        return

    from concurrent.futures import ProcessPoolExecutor
    pool, pending = None, {}
    # 按估算耗时降序派发（LPT），避免大文件落在队列尾部造成长尾等待；resolve() 仍按调用方原顺序消费。
    ordered = sorted(jobs, key=_weight, reverse=True)
    queue = iter(ordered)
    queued = {item["id"] for item in ordered}

    def fill():
        # 约束待处理数，避免首条大记录阻塞时缓存整库结果；跳过主线程已本地消费的会话。
        nonlocal queue
        while pool is not None and len(pending) < 2 * count:
            item = next(queue, None)
            if item is None:
                break
            sid = item["id"]
            if sid not in queued:
                continue
            queued.discard(sid)
            small = {k: item[k] for k in ("id", "src", "ws", "_raw_ws", "file", "path") if k in item}
            try:
                pending[sid] = pool.submit(_read, analyze, small, options, tokens)
            except (OSError, RuntimeError):
                queue = iter(())
                queued.clear()
                break

    def resolve(s, local):
        sid = s["id"]
        task = pending.pop(sid, None)
        if task is not None:
            try:
                result = task.result()
            except Exception:
                # 子进程不可用时只重算该会话。读取错误由原串行路径按各端点语义处理。
                result = local()
            fill()
            return result
        queued.discard(sid)
        return local()

    try:
        try:
            pool = ProcessPoolExecutor(count, mp_context=host.G._mp_ctx())
        except (OSError, RuntimeError, ValueError):
            pass
        fill()
        yield resolve
    finally:
        try:
            for future in pending.values():
                future.cancel()
            if pool is not None:
                pool.shutdown()
        finally:
            _POOL_SLOT.release()
