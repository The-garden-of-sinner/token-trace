"""设备内存探测：给会话缓存定预算用。

只回答三个问题——物理内存总量、当前可用内存、本进程 RSS；探测失败一律
返回 None，绝不抛异常。缓存策略不在这里，在 trace_server.Store 里。

可用内存的口径按平台取「不挤占系统就能拿到的量」：Linux 用 MemAvailable
（已经把可回收页算进来），Windows 用 GlobalMemoryStatusEx 的 ullAvailPhys，
macOS 用 free + inactive + speculative。三者都不包含 swap，够保守。
"""
import os
import sys
import threading

_MB = 1048576.0
_DARWIN = sys.platform == "darwin"


def _meminfo_linux():
    """返回 (总内存 MB, 可用 MB)；字段缺失时对应项为 None。"""
    info = {}
    with open("/proc/meminfo", encoding="utf-8") as fh:
        for line in fh:
            key, _, rest = line.partition(":")
            parts = rest.split()
            if parts:
                try:
                    info[key.strip()] = int(parts[0])       # 单位 kB
                except ValueError:
                    continue
    total = info.get("MemTotal")
    avail = info.get("MemAvailable")
    if avail is None:      # 老内核（< 3.14）没有 MemAvailable，退回三项之和
        parts = (info.get("MemFree"), info.get("Buffers"), info.get("Cached"))
        avail = sum(p or 0 for p in parts) if any(p is not None for p in parts) else None
    return (round(total / 1024.0, 1) if total else None,
            round(avail / 1024.0, 1) if avail else None)


def _meminfo_windows():
    import ctypes
    from ctypes import wintypes

    class Status(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    st = Status()
    st.dwLength = ctypes.sizeof(st)
    fn = ctypes.windll.kernel32.GlobalMemoryStatusEx
    fn.argtypes = [ctypes.c_void_p]
    fn.restype = wintypes.BOOL
    if not fn(ctypes.byref(st)):
        return None, None
    return (round(st.ullTotalPhys / _MB, 1), round(st.ullAvailPhys / _MB, 1))


def _meminfo_darwin():
    """macOS：总量取 sysctl，可用取 vm_stat（free + inactive + speculative）。"""
    import re
    import subprocess

    def run(*args):
        return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=3, check=False).stdout.decode("utf-8", "replace")

    total = None
    raw = run("sysctl", "-n", "hw.memsize").strip()
    if raw.isdigit():
        total = round(int(raw) / _MB, 1)
    avail = None
    out = run("vm_stat")
    m = re.search(r"page size of (\d+) bytes", out)
    page = int(m.group(1)) if m else 4096
    pages = {}
    for line in out.splitlines():
        m = re.match(r"^([^:]+):\s+(\d+)\.", line)
        if m:
            pages[m.group(1).strip()] = int(m.group(2))
    keys = ("Pages free", "Pages inactive", "Pages speculative")
    if any(k in pages for k in keys):
        avail = round(sum(pages.get(k, 0) for k in keys) * page / _MB, 1)
    return total, avail


def total_mb():
    """物理内存总量（MB）；探测失败返回 None。"""
    return _platform()[0]


def available_mb():
    """当前可用内存（MB，不含 swap）；探测失败返回 None。"""
    return _platform()[1]


_PLATFORM_CACHE = {}


def _platform():
    """(总内存, 可用内存)；同一次进程里只探测一次，Available 变化由调用方重取。"""
    if "probe" in _PLATFORM_CACHE:
        return _PLATFORM_CACHE["probe"]
    total = avail = None
    try:
        if os.name == "nt":
            total, avail = _meminfo_windows()
        elif _DARWIN:
            total, avail = _meminfo_darwin()
        else:
            total, avail = _meminfo_linux()
    except (OSError, AttributeError, ValueError, ImportError, RuntimeError):
        pass
    _PLATFORM_CACHE["probe"] = (total, avail)
    return total, avail


def live_available_mb():
    """重新读一次可用内存（不缓存）：内存压力会随其它程序变化。"""
    try:
        if os.name == "nt":
            return _meminfo_windows()[1]
        if _DARWIN:
            return _meminfo_darwin()[1]
        return _meminfo_linux()[1]
    except (OSError, AttributeError, ValueError, ImportError, RuntimeError):
        return None


def process_tree_stats():
    """本进程树子进程数与合计 PSS（MB）；仅 Linux 读 /proc，其余平台安全降级。"""
    if not sys.platform.startswith("linux"):
        return {"child_count": 0, "tree_pss_mb": None}
    try:
        root = os.getpid()
        by_ppid = {}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % entry, encoding="utf-8", errors="replace") as fh:
                    ppid = int(fh.read().rsplit(")", 1)[1].split()[1])
                by_ppid.setdefault(ppid, []).append(int(entry))
            except (OSError, ValueError, IndexError):
                continue
        tree, stack = [], [root]
        while stack:
            pid = stack.pop()
            tree.append(pid)
            stack.extend(by_ppid.get(pid, ()))
        pss_kib = 0
        saw_pss = False
        for pid in tree:
            try:
                with open("/proc/%d/smaps_rollup" % pid, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if line.startswith("Pss:"):
                            pss_kib += int(line.split()[1])
                            saw_pss = True
                            break
            except (OSError, ValueError, IndexError):
                continue
        return {"child_count": max(0, len(tree) - 1),
                "tree_pss_mb": round(pss_kib / 1024.0, 1) if saw_pss else None}
    except (OSError, ValueError):
        return {"child_count": 0, "tree_pss_mb": None}


def rss_mb():
    """本进程常驻内存（MB）。Linux 读 /proc，Windows 用 psapi，macOS 用 getrusage。"""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD),
                            ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t),
                            ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]

            k32 = ctypes.windll.kernel32
            get_cur = k32.GetCurrentProcess
            get_cur.argtypes = []
            get_cur.restype = wintypes.HANDLE
            get_pmi = ctypes.windll.psapi.GetProcessMemoryInfo
            get_pmi.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
            get_pmi.restype = wintypes.BOOL
            m = PMC()
            m.cb = ctypes.sizeof(m)
            if not get_pmi(get_cur(), ctypes.byref(m), m.cb):
                return None
            return round(m.WorkingSetSize / _MB, 1)
        if _DARWIN:
            import resource
            return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / _MB, 1)
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024.0, 1)
    except (OSError, AttributeError, ValueError, ImportError):
        pass
    return None


_LIBC = []
_LIBC_LOCK = threading.Lock()


def _get_libc():
    if not sys.platform.startswith("linux"):
        return None
    if not _LIBC:
        with _LIBC_LOCK:
            if not _LIBC:
                libc = None
                try:
                    import ctypes
                    try:
                        libc = ctypes.CDLL("libc.so.6")
                    except OSError:
                        # musl 等没有 soname 的发行版：从当前进程符号表取
                        libc = ctypes.CDLL(None)
                    if not hasattr(libc, "malloc_trim"):
                        libc = None
                except (OSError, ImportError):
                    libc = None
                _LIBC.append(libc)
    return _LIBC[0]


def trim():
    """把已释放的堆内存还给系统；返回是否真的做了裁剪。

    Python 释放大对象后，glibc 往往只把空闲块留在 arena 里而不交还 OS，RSS 就
    停在高水位：清空 357 个会话的全文缓存后实测仍占 404 MB，裁剪后回到 123 MB。

    **只对 Linux + glibc 有意义**，因此这里先做平台判断：Windows 的 HeapAlloc /
    macOS 的 malloc zone 各有自己的归还策略，也没有 malloc_trim 这个入口，直接
    返回 False，既不加载 libc 也不产生任何副作用。定位/滥用失败一律静默降级，
    裁剪是「锦上添花」，绝不能因为它让服务出错。
    """
    libc = _get_libc()
    if libc is None:
        return False
    try:
        import gc
        gc.collect()
        return bool(libc.malloc_trim(0))
    except (AttributeError, OSError):
        return False


def trim_supported():
    """本平台是否支持手工裁剪堆（探测一次，结果缓存；不触发 gc）。"""
    return _get_libc() is not None


def cache_budget_mb(share=0.5, keep_free_mb=512.0, cap_mb=0.0, total_share=0.25):
    """留给会话全文缓存的预算（MB）。

    三重上限取最小值，全部失败时返回 None（调用方退回按会话数定容）：

    - ``keep_free_mb``：先给系统留出的余量，不参与预算；
    - ``share``：可用内存里最多拿多少（默认一半，另一半留给 UI/解析峰值）；
    - ``total_share``：物理总量的占比上限，避免小可用量大机器的误判；
    - ``cap_mb``：用户显式上限（--cache-mb）。
    """
    avail = live_available_mb()
    total = total_mb()
    if avail is None and total is None:
        return None
    limits = []
    if avail is not None:
        limits.append(max(0.0, avail - keep_free_mb) * share)
    if total is not None:
        limits.append(total * total_share)
    if cap_mb and cap_mb > 0:
        limits.append(float(cap_mb))
    if not limits:
        return None
    return round(min(limits), 1)
