"""跨平台 zstd 解压，Codex 的 `.jsonl.zst` 与 DSH 的 `.jsonl.zstd` 共用。

追加写入的会话文件常常是**多帧拼接**（每 flush 一次就是一帧），只解第一帧
会静默丢掉后面的内容，所以这里统一走流式接口，一次调用跨全部帧。

仍然是零第三方依赖：优先 ctypes 直连系统 libzstd（Linux 的 libzstd.so.1、
macOS 的 libzstd.dylib、Windows 的 libzstd.dll / zstd.dll），找不到再退到
`zstd` 命令行，最后才试 Python 3.14 的 `compression.zstd` 与已安装的第三方包。
全都不行时抛 RuntimeError，由调用方跳过该源并打印一行原因。
"""
import ctypes
import ctypes.util
import io
import os
import shutil
import subprocess
import sys
import threading


class _In(ctypes.Structure):
    _fields_ = [("src", ctypes.c_void_p), ("size", ctypes.c_size_t),
                ("pos", ctypes.c_size_t)]


class _Out(ctypes.Structure):
    _fields_ = [("dst", ctypes.c_void_p), ("size", ctypes.c_size_t),
                ("pos", ctypes.c_size_t)]


_CHUNK = 1 << 19
_TL = threading.local()          # 每线程复用的解压器与输出缓冲（见 _DecState）


class _DecState(object):
    """单线程可复用的 libzstd 解压器 + 512 KB 输出缓冲。

    每次调用重新 `ZSTD_initDStream` 即可解新输入（含多帧），线程退出时释放 DStream。
    复用省掉每文件 create/free DStream 与 create_string_buffer 的分配清零。
    """
    __slots__ = ("ds", "buf", "ob", "lib")

    def __init__(self, lib):
        ds = lib.ZSTD_createDStream()
        if not ds:
            raise RuntimeError("ZSTD_createDStream 返回空")
        self.ds = ds
        self.buf = ctypes.create_string_buffer(_CHUNK)
        self.ob = _Out(ctypes.cast(self.buf, ctypes.c_void_p), _CHUNK, 0)
        self.lib = lib

    def __del__(self):
        ds = self.ds
        if ds:
            self.ds = None
            try:
                self.lib.ZSTD_freeDStream(ds)
            except Exception:
                pass


_NAMES = ("libzstd.so.1", "libzstd.so", "libzstd.dylib", "libzstd.dll", "zstd.dll")
_HINTS = (
    "/usr/lib/x86_64-linux-gnu/libzstd.so.1",
    "/usr/lib/aarch64-linux-gnu/libzstd.so.1",
    "/usr/lib/arm-linux-gnueabihf/libzstd.so.1",
    "/usr/lib/libzstd.so.1",
    "/usr/local/lib/libzstd.so",
    "/opt/homebrew/lib/libzstd.dylib",
    "/opt/local/lib/libzstd.dylib",
)

_IN_CHUNK = 1 << 18
DEC = None          # 解析一次后缓存：callable(bytes) -> bytes，或 False 表示不可用
_STREAM_LINES = None
_REASON = ""
_LOAD_LOCK = threading.Lock()


def _win_hints():
    """Windows 没有系统级 libzstd，沿 PATH 和几个常见安装位置找。"""
    if os.name != "nt":
        return []
    out = []
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramW6432", r"C:\Program Files")):
        dirs += [os.path.join(base, "Git", "mingw64", "bin"),
                 os.path.join(base, "Git", "usr", "bin")]
    for d in dirs:
        for f in ("libzstd.dll", "zstd.dll"):
            p = os.path.join(d, f)
            if os.path.exists(p):
                out.append(p)
    return out


def _candidates():
    seen = set()
    # Linux 动态链接器可直接解析 SONAME。先尝试常用库，避免每个新 worker
    # 都由 find_library 启动 ldconfig / gcc / ld。加载失败仍按原顺序探测。
    if sys.platform.startswith("linux"):
        seen.add("libzstd.so.1")
        yield "libzstd.so.1"
    for n in _NAMES:
        try:
            found = ctypes.util.find_library(n)
        except Exception:
            found = None
        for c in (found, n):
            if c and c not in seen:
                seen.add(c)
                yield c
    for p in list(_HINTS) + _win_hints():
        if p and p not in seen:
            seen.add(p)
            yield p


def _bind(lib):
    lib.ZSTD_createDStream.restype = ctypes.c_void_p
    lib.ZSTD_freeDStream.argtypes = [ctypes.c_void_p]
    lib.ZSTD_freeDStream.restype = ctypes.c_size_t
    lib.ZSTD_initDStream.argtypes = [ctypes.c_void_p]
    lib.ZSTD_initDStream.restype = ctypes.c_size_t
    lib.ZSTD_decompressStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Out),
                                          ctypes.POINTER(_In)]
    lib.ZSTD_decompressStream.restype = ctypes.c_size_t
    lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
    lib.ZSTD_isError.restype = ctypes.c_uint

    def dec(raw):
        if type(raw) is not bytes:
            raw = bytes(raw)
        st = getattr(_TL, "st", None)
        if st is None or st.lib is not lib:
            st = _DecState(lib)
            _TL.st = st
        ds, buf, ob = st.ds, st.buf, st.ob
        rc = lib.ZSTD_initDStream(ds)
        if lib.ZSTD_isError(rc):
            raise RuntimeError("ZSTD_initDStream 失败")
        # c_char_p 直接指向 bytes 内部缓冲（长度单独传），不再整份复制一遍输入；
        # 局部变量 src 保证解码期间缓冲存活。
        src = ctypes.c_char_p(raw)
        inb = _In(ctypes.cast(src, ctypes.c_void_p).value, len(raw), 0)
        out = []
        rc = 0
        # 输入吃完不等于输出吃完：ZSTD_decompressStream 可能在 inb 耗尽时仍
        # 返回 rc > 0（解码器内部还有未取出数据）。只判 inb.pos < inb.size
        # 会在文件尾部静默丢数据。
        while inb.pos < inb.size or rc > 0:
            prev_in = inb.pos
            ob.pos = 0
            rc = lib.ZSTD_decompressStream(ds, ctypes.byref(ob),
                                           ctypes.byref(inb))
            if lib.ZSTD_isError(rc):
                raise RuntimeError("zstd 解码失败（输入可能被截断）")
            if ob.pos:
                out.append(buf.raw if ob.pos == _CHUNK
                           else ctypes.string_at(buf, ob.pos))
            elif inb.pos == prev_in:
                break       # 无输入进展也无输出：输入被截断，保留已解部分
        return b"".join(out)

    def stream_lines(path, strip_nl=False):
        st = getattr(_TL, "st", None)
        if st is None or st.lib is not lib:
            st = _DecState(lib)
            _TL.st = st
        ds, buf, ob = st.ds, st.buf, st.ob
        rc = lib.ZSTD_initDStream(ds)
        if lib.ZSTD_isError(rc):
            raise RuntimeError("ZSTD_initDStream 失败")
        carry = []
        with open(path, "rb") as fh:
            eof = False
            while not eof:
                raw = fh.read(_IN_CHUNK)
                if not raw:
                    eof = True
                    if rc == 0:
                        break
                    src = None
                    inb = _In(None, 0, 0)
                else:
                    src = ctypes.c_char_p(raw)
                    inb = _In(ctypes.cast(src, ctypes.c_void_p).value, len(raw), 0)
                while inb.pos < inb.size or rc > 0:
                    prev_in = inb.pos
                    ob.pos = 0
                    rc = lib.ZSTD_decompressStream(ds, ctypes.byref(ob), ctypes.byref(inb))
                    if lib.ZSTD_isError(rc):
                        raise RuntimeError("zstd 解码失败（输入可能被截断）")
                    if ob.pos:
                        data = buf.raw if ob.pos == _CHUNK else ctypes.string_at(buf, ob.pos)
                        nl = data.find(b"\n")
                        if nl < 0:
                            carry.append(data)
                        else:
                            parts = data.split(b"\n")
                            if carry:
                                carry.append(parts[0])
                                parts[0] = b"".join(carry)
                                carry.clear()
                            tail = parts.pop()
                            if tail:
                                carry.append(tail)
                            if strip_nl:
                                yield from parts
                            else:
                                for line in parts:
                                    yield line + b"\n"
                    elif inb.pos == prev_in:
                        if eof:
                            rc = 0
                        break
        if carry:
            yield b"".join(carry)

    return dec, stream_lines


def _cli():
    exe = shutil.which("zstd") or shutil.which("zstd.exe")
    if not exe:
        return None, ""

    def dec(raw):
        kw = {"input": raw, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
              "timeout": 180}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            r = subprocess.run([exe, "-dc", "-q"], **kw)
        except (OSError, subprocess.SubprocessError) as e:
            raise RuntimeError("zstd 命令行不可用：%s" % e)
        if r.returncode != 0:
            raise RuntimeError("zstd 返回 %d：%s" %
                               (r.returncode,
                                r.stderr.decode("utf-8", "replace")[:120]))
        return r.stdout

    return dec, exe


def _module():
    """最后兜底：3.14 标准库或已装的第三方包。多帧场景不保证，但聊胜于无。"""
    try:
        from compression import zstd as m          # Python 3.14+
        return (lambda raw: m.decompress(raw)), "compression.zstd"
    except Exception:
        pass
    try:
        import zstandard as m
        def _zstd_mod(raw, _m=m):
            dec = _m.ZstdDecompressor()
            try:
                sr = dec.stream_reader(io.BytesIO(raw), read_across_frames=True)
            except TypeError:
                sr = dec.stream_reader(io.BytesIO(raw))
            with sr as r:
                return r.read()
        return _zstd_mod, "zstandard"
    except Exception:
        pass
    try:
        import pyzstd as m
        return (lambda raw: m.decompress(raw)), "pyzstd"
    except Exception:
        pass
    return None, ""


def _load():
    global DEC, _STREAM_LINES, _REASON
    if DEC is not None:
        return DEC
    with _LOAD_LOCK:
        if DEC is not None:
            return DEC
        tried = []
        for c in _candidates():
            try:
                dec, sl = _bind(ctypes.CDLL(c))
            except (OSError, AttributeError) as e:
                tried.append("%s(%s)" % (c, type(e).__name__))
                continue
            DEC = dec
            _STREAM_LINES = sl
            return DEC
        dec, how = _cli()
        if dec:
            DEC = dec
            return DEC
        dec, how = _module()
        if dec:
            DEC = dec
            return DEC
        DEC = False
        _REASON = ("系统里没有可用的 zstd（试过 %s）"
                   % (", ".join(tried[:4]) or "ctypes 候选库"))
        return DEC


def available():
    return bool(_load())


def reason():
    _load()
    return _REASON


def decompress(raw):
    dec = _load()
    if not dec:
        raise RuntimeError(_REASON or "zstd 不可用")
    return dec(raw)


def iter_lines(path):
    """流式按行解压 .zst（libzstd 可用时峰值约 1 MB，避免 2–3× 整文件内存尖峰）。"""
    dec = _load()
    if not dec:
        raise RuntimeError(_REASON or "zstd 不可用")
    sl = _STREAM_LINES
    if sl is not None:
        yield from sl(path)
        return
    with open(path, "rb") as f:
        stream = io.BytesIO(dec(f.read()))
    with stream:
        for line in stream:
            yield line


def iter_lines_raw(path):
    """同 iter_lines，但免拼行尾 b'\\n'（供不依赖换行符的 JSONL 解析器省去整文件二次拷贝）。"""
    dec = _load()
    if not dec:
        raise RuntimeError(_REASON or "zstd 不可用")
    sl = _STREAM_LINES
    if sl is not None:
        yield from sl(path, strip_nl=True)
        return
    with open(path, "rb") as f:
        stream = io.BytesIO(dec(f.read()))
    with stream:
        for line in stream:
            yield line.rstrip(b"\n")
