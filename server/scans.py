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
    biggest = max(sizes) / _MIB
    count = min(4, g._cpu_workers() - 1, max(2, size // (24 * _MIB)),
                int(avail / 3 / (64 + 3 * biggest)))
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
    queue = iter(jobs)

    def fill():
        # 约束待处理数，避免首条大记录阻塞时缓存整库结果。
        nonlocal queue
        while pool is not None and len(pending) < 2 * count:
            item = next(queue, None)
            if item is None:
                break
            small = {k: item[k] for k in ("id", "src", "ws", "_raw_ws", "file", "path") if k in item}
            try:
                pending[item["id"]] = pool.submit(_read, analyze, small, options, tokens)
            except (OSError, RuntimeError):
                queue = iter(())
                break

    def resolve(s, local):
        task = pending.pop(s["id"], None)
        if task is not None:
            try:
                result = task.result()
            except Exception:
                # 子进程不可用时只重算该会话。读取错误由原串行路径按各端点语义处理。
                result = local()
            fill()
            return result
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
