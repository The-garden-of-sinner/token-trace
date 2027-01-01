# -*- coding: utf-8 -*-
"""会话级轻量 3-gram/2-gram Bloom Filter（自适应 1/4/16 KiB，零写盘、零假阴性）。

设计要点：
- 仅提取 `[a-z0-9_]{3,}`（ASCII 3-gram）与 `[\\u4e00-\\u9fff]{2,}`（CJK 2-gram）；
- 只要查询词中包含至少一个 >=3 ASCII 或 >=2 CJK 连续段，该段的所有 n-gram
  必然在包含它的任意原文里出现过 -> 数学上保证零假阴性；
- 哈希用确定性的 zlib.crc32（不依赖 Python 进程随机 hash seed），单次 32-bit
  CRC 派生两个位下标（最大档 16 KiB = 131,072 bit；小档取其低位截断），
  既可跨 spawn 子进程 pickle，又可供可选 SQLite 倒排表直接存 uint32；
- 用 256 字节 C 层 `bytes.translate().split()` 替代全量 Unicode 正则扫描，
  把单会话构建速度提升 3–4×；并对本地 JSONL 提供 `bloom_from_raw_bytes()`
  供后台线程在 deep 索引就绪后异步预热，彻底消除 deep 阶段构建开销。
"""

from array import array
import re
import zlib

from core.text import strip_image_payloads

# 自适应位图：按唯一 gram 数在 1 KiB / 4 KiB / 16 KiB 三档 2 次幂尺寸中选最小且保持
# >=16 bit/gram（双哈希单 gram 假阳性 <=~1.4%，多 gram 查询按乘积再压低）的一档。
# BLOOM_BYTES 是最大档，也是饱和全 1 位图的尺寸（零假阴性兜底）。
BLOOM_BYTES = 16384
_BLOOM_BITS = BLOOM_BYTES * 8
_MASK = _BLOOM_BITS - 1
BLOOM_MIN_BYTES = 1024
BLOOM_MID_BYTES = 4096
_BITS_PER_GRAM = 16
_RUN_RE = re.compile(r"[a-z0-9_]{3,}|[\u4e00-\u9fff]{2,}")
_HEX_B = frozenset(b"0123456789abcdefABCDEF")

# 256 字节映射表：A-Z -> a-z，保留 a-z0-9_ 与 UTF-8 多字节（>=0x80），其余 ASCII 变空格。
# C 层 bytes.translate + split() 运行在 ~400 MB/s，远快于逐块 Unicode 正则。
_T256 = bytearray(256)
for _c in range(256):
    if 65 <= _c <= 90:
        _T256[_c] = _c + 32
    elif 97 <= _c <= 122 or 48 <= _c <= 57 or _c == 95 or _c >= 128:
        _T256[_c] = _c
    else:
        _T256[_c] = 32
_T256 = bytes(_T256)

# 饱和上限（双闸门，零假阴性不变）：
# 1) 唯一 gram 上限限制构建开销。纯 ASCII 3-gram 全集为 37^3 = 50,653。
# 2) 原始发射量保护上限 RAW_GRAM_CAP = 400,000：在进入逐 3-gram 切片循环前先做 O(|tokens|)
#    极速预估，超大会话（几百 MB Codex rollout 含数百万 token，曾枚举 3200 万 3-gram 耗时 29 s）
#    可在 ~1 ms 内零分配直接退出。
GRAM_CAP = 50_000
RAW_GRAM_CAP = 400_000
# 倒排索引（keep_grams=True）使用更高的独立上限：常规与大会话仍保留精确 gram 集合；
# 仅超大规模异常会话（如数百 MB 随机文本）放弃入倒排（返回 grams=None + 全 1 位图），
# 检索时自动回退流式扫描，仍保证零假阴性且不阻塞同步。
KEEP_GRAM_CAP = 120_000
KEEP_RAW_GRAM_CAP = 2_000_000


def _hashes_from_tokens(seen_b, cap=None, raw_cap=None):
    """把已去重的原始 UTF-8 token 集合提取为去重后的 uint32 crc32 gram 集合。

    `cap`（唯一 gram 上限）或 `raw_cap`（原始发射量保护上限）非空且超限时立即返回 None，
    调用方按全 1 饱和位图处理（may_contain 恒为 True，零假阴性不变）；
    keep_grams=True 超限时同时返回 grams=None，跳过入倒排以回退流式扫描。"""
    g_raw = set()
    cjk_tokens = []
    raw_cnt = 0
    if raw_cap is not None:
        # 单趟分离 ASCII / 非 ASCII 并预估原始 3-gram 发射量：超限可在 ~1 ms 内零切片退出，
        # 未超限时主循环免去重复 isascii() 与 raw_cap 判断。
        ascii_tokens = []
        for tok in seen_b:
            if tok.isascii():
                n = len(tok)
                if n >= 3:
                    raw_cnt += n - 2
                    if raw_cnt > raw_cap:
                        return None
                    ascii_tokens.append(tok)
            else:
                cjk_tokens.append(tok)
        for tok in ascii_tokens:
            span = len(tok) - 2
            if cap is not None and span > 4096:
                for base in range(0, span, 4096):
                    end = base + 4096 if base + 4096 < span else span
                    for i in range(base, end):
                        g_raw.add(tok[i:i + 3])
                    if len(g_raw) > cap:
                        return None
            else:
                for i in range(span):
                    g_raw.add(tok[i:i + 3])
                if cap is not None and len(g_raw) > cap:
                    return None
    else:
        for tok in seen_b:
            if tok.isascii():
                n = len(tok)
                if n >= 3:
                    span = n - 2
                    if cap is not None and span > 4096:
                        for base in range(0, span, 4096):
                            end = base + 4096 if base + 4096 < span else span
                            for i in range(base, end):
                                g_raw.add(tok[i:i + 3])
                            if len(g_raw) > cap:
                                return None
                    else:
                        for i in range(span):
                            g_raw.add(tok[i:i + 3])
                        if cap is not None and len(g_raw) > cap:
                            return None
            else:
                cjk_tokens.append(tok)
    if cjk_tokens:
        text_u = b" ".join(cjk_tokens).decode("utf-8", "ignore")
        runs = set(_RUN_RE.findall(text_u))
        if raw_cap is not None:
            for run in runs:
                raw_cnt += (len(run) - 2) if ord(run[0]) < 128 else (len(run) - 1)
                if raw_cnt > raw_cap:
                    return None
        for run in runs:
            if ord(run[0]) < 128:
                raw = run.encode("ascii")
                span = len(raw) - 2
                for i in range(span):
                    g_raw.add(raw[i:i + 3])
            else:
                # _RUN_RE 保证非 ASCII 段全落在 [\u4e00-\u9fff]，UTF-8 恒为 3 字节/字。
                rb = run.encode("utf-8")
                for i in range(0, len(rb) - 3, 3):
                    g_raw.add(rb[i:i + 6])
            if cap is not None and len(g_raw) > cap:
                return None
    crc = zlib.crc32
    return {crc(g) & 0xFFFFFFFF for g in g_raw}


def bloom_size_for(n_grams):
    """按唯一 gram 数选位图字节数（1024 / 4096 / 16384，均为 2 次幂）。"""
    need = n_grams * _BITS_PER_GRAM
    if need <= BLOOM_MIN_BYTES * 8:
        return BLOOM_MIN_BYTES
    if need <= BLOOM_MID_BYTES * 8:
        return BLOOM_MID_BYTES
    return BLOOM_BYTES


def _bloom_from_u32(u32_set):
    size = bloom_size_for(len(u32_set))
    buf = bytearray(size)
    mask = size * 8 - 1
    for h in u32_set:
        h1 = h & mask
        h2 = ((h * 0x9E3779B1) >> 15) & mask
        buf[h1 >> 3] |= 1 << (h1 & 7)
        buf[h2 >> 3] |= 1 << (h2 & 7)
    return bytes(buf)


def pack_u32(u32_iter):
    """把 uint32 gram 集合压成有序紧凑字节串（4 B/gram，适合 IPC 与 SQLite 存储）。"""
    arr = array("I", sorted(u32_iter))
    return arr.tobytes()


class BloomBuilder(object):
    """单会话构建器：分块攒批做 C 层字节切词去重，finish() 一次性生成位图与 uint32 gram。"""
    __slots__ = ("_acc", "_acc_len", "_seen_b", "_keep_grams", "_u32", "_bloom", "_next_check")

    def __init__(self, keep_grams=False):
        self._acc = []
        self._acc_len = 0
        self._seen_b = set()
        self._keep_grams = bool(keep_grams)
        self._u32 = None
        self._bloom = None
        self._next_check = 0

    def _flush(self):
        if not self._acc:
            return
        raw = "\n".join(self._acc).encode("utf-8", "ignore")
        self._acc.clear()
        self._acc_len = 0
        self._seen_b.update(raw.translate(_T256).split())

    def add(self, text):
        if not text or self._bloom is not None:
            return
        self._acc.append(text)
        self._acc_len += len(text)
        if self._acc_len >= 1048576:
            self._flush()
            # 只数去重后的纯 ASCII token，得到最终发射量的下界。超过上限后
            # 必然回退全 1 位图，此后不再为大段工具输出切词或持有 token。
            # 检查间隔按集合大小倍增，避免重复日志导致反复遍历同一集合。
            if len(self._seen_b) >= self._next_check:
                self._next_check = max(1, len(self._seen_b) * 2)
                remaining = KEEP_RAW_GRAM_CAP if self._keep_grams else RAW_GRAM_CAP
                for tok in self._seen_b:
                    if tok.isascii() and len(tok) > 2:
                        remaining -= len(tok) - 2
                        if remaining < 0:
                            self._bloom = b"\xff" * BLOOM_BYTES
                            self._seen_b.clear()
                            break

    def _finalize(self):
        if self._bloom is not None:
            return
        self._flush()
        u32 = _hashes_from_tokens(
            self._seen_b,
            cap=KEEP_GRAM_CAP if self._keep_grams else GRAM_CAP,
            raw_cap=KEEP_RAW_GRAM_CAP if self._keep_grams else RAW_GRAM_CAP)
        self._seen_b.clear()
        if u32 is None:                 # 饱和：全 1 位图，零假阴性不变；keep_grams 返回 None 跳过入倒排
            self._bloom = b"\xff" * BLOOM_BYTES
            self._u32 = None
            return
        self._bloom = _bloom_from_u32(u32)
        if self._keep_grams:
            self._u32 = u32

    def finish(self):
        self._finalize()
        return self._bloom

    def grams_u32(self):
        """返回排序后的 array('I').tobytes()；若超出 keep_grams 上限而饱和则返回 None（跳过入倒排）。"""
        self._finalize()
        if self._u32 is None:
            return None
        return pack_u32(self._u32)


def bloom_from_raw_bytes(raw_bytes, keep_grams=False):
    """直接从本地 JSONL 原始 UTF-8 字节构建 16 KiB Bloom（数学零假阴性，含 \\uXXXX 兜底）。

    若 `keep_grams=True`，返回 `(bloom_bytes, packed_u32_bytes)`；否则返回 `bloom_bytes`。
    """
    if not raw_bytes:
        empty = bytes(BLOOM_MIN_BYTES)
        return (empty, b"") if keep_grams else empty
    seen_b = set()
    chunk = 2 * 1024 * 1024
    raw_cap = KEEP_RAW_GRAM_CAP if keep_grams else RAW_GRAM_CAP
    saturated = [False]
    next_check = [0]

    def _check_sat():
        if len(seen_b) >= next_check[0]:
            next_check[0] = max(1, len(seen_b) * 2)
            rem = raw_cap
            for tok in seen_b:
                if tok.isascii() and len(tok) > 2:
                    rem -= len(tok) - 2
                    if rem < 0:
                        saturated[0] = True
                        seen_b.clear()
                        return True
        return False

    def _feed(buf):
        if saturated[0]:
            return
        n = len(buf)
        if n <= chunk:
            seen_b.update(buf.translate(_T256).split())
            if _check_sat():
                return
        else:
            # 2 MB 块切分时保留 64 字节边界重叠，防止词被跨块截断造成漏 gram
            for off in range(0, n, chunk):
                lo = max(0, off - 64) if off else 0
                seen_b.update(buf[lo:off + chunk].translate(_T256).split())
                if _check_sat():
                    return
        # JSON 里若含 \uXXXX 转义的中文/ASCII，用 C 层 bytes.find 定位并跳过 \u0000-\u002f
        # （含海量 ANSI \u001b 颜色码）等非词字符区间，避免 Python 正则全文件逐字节扫描。
        if b"\\u" in buf:
            extra = []
            find = buf.find
            hexset = _HEX_B
            pos = find(b"\\u")
            while pos >= 0:
                start = pos
                cur = pos
                any_keep = False
                while cur + 6 <= n and buf[cur] == 92 and buf[cur + 1] == 117:
                    h0 = buf[cur + 2]
                    h1 = buf[cur + 3]
                    h2 = buf[cur + 4]
                    h3 = buf[cur + 5]
                    if h0 in hexset and h1 in hexset and h2 in hexset and h3 in hexset:
                        if (52 <= h0 <= 57) or (h0 == 48 and h1 == 48 and 51 <= h2 <= 55):
                            any_keep = True
                            cur += 6
                            continue
                        if not any_keep:
                            cur += 6
                        break
                    break
                if any_keep:
                    try:
                        pre = buf[max(0, start - 6):start].decode("utf-8", "ignore")
                        mid = buf[start:cur].decode("unicode_escape")
                        suf = buf[cur:min(n, cur + 6)].decode("utf-8", "ignore")
                        extra.append(pre + mid + suf)
                    except UnicodeDecodeError:
                        pass
                    pos = find(b"\\u", cur)
                else:
                    pos = find(b"\\u", cur if cur > pos else pos + 2)
            if extra:
                seen_b.update(" ".join(extra).encode("utf-8", "ignore").translate(_T256).split())

    if b"base64," in raw_bytes or (b'"media_type"' in raw_bytes and b"image/" in raw_bytes):
        # 图片 base64 属于高熵编码字节，提 gram 会瞬间打满 3-gram 空间（甚至触发饱和退出倒排）。
        # 按换行对齐分块剥离并直接流式喂入 seen_b，避免合并回整份大 bytes 造成双倍峰值内存。
        pos, total, step = 0, len(raw_bytes), 8 * 1024 * 1024
        while pos < total and not saturated[0]:
            end = min(total, pos + step)
            if end < total:
                nl = raw_bytes.find(b"\n", end)
                end = total if nl < 0 else nl
            _feed(strip_image_payloads(raw_bytes[pos:end]))
            pos = end + 1 if end < total else total
    else:
        _feed(raw_bytes)
    if saturated[0]:
        bf = b"\xff" * BLOOM_BYTES
        return (bf, None) if keep_grams else bf
    u32 = _hashes_from_tokens(
        seen_b,
        cap=KEEP_GRAM_CAP if keep_grams else GRAM_CAP,
        raw_cap=raw_cap)
    if u32 is None:                     # 饱和：全 1 位图，keep_grams 返回 None 跳过入倒排（零假阴性）
        bf = b"\xff" * BLOOM_BYTES
        return (bf, None) if keep_grams else bf
    bf = _bloom_from_u32(u32)
    if keep_grams:
        return bf, pack_u32(u32)
    return bf


def query_grams_u32(term):
    """提取查询词对应的唯一 uint32 crc32 gram 列表（ASCII 3-gram + CJK 2-gram）。"""
    if not term:
        return ()
    runs = _RUN_RE.findall(term.lower())
    if not runs:
        return ()
    out = []
    seen = set()
    crc = zlib.crc32
    for run in runs:
        if ord(run[0]) < 128:
            raw = run.encode("ascii")
            for i in range(len(raw) - 2):
                h = crc(raw[i:i + 3]) & 0xFFFFFFFF
                if h not in seen:
                    seen.add(h)
                    out.append(h)
        else:
            for i in range(len(run) - 1):
                h = crc(run[i:i + 2].encode("utf-8")) & 0xFFFFFFFF
                if h not in seen:
                    seen.add(h)
                    out.append(h)
    return tuple(out)


def query_checks(term):
    """提取查询词对应的 (byte_index, bit_mask) 列表；不可筛选时返回空元组。

    下标按最大档（16 KiB）计算；较小 2 次幂位图的位下标恰为其低位截断，
    故 may_contain 只需 `byte_index & (len-1)`，bit_mask 不变，对所有档位零假阴性。"""
    u32s = query_grams_u32(term)
    if not u32s:
        return ()
    checks = []
    mask = _MASK
    for h in u32s:
        h1 = h & mask
        h2 = ((h * 0x9E3779B1) >> 15) & mask
        checks.append((h1 >> 3, 1 << (h1 & 7)))
        checks.append((h2 >> 3, 1 << (h2 & 7)))
    return tuple(checks)


def may_contain(bloom_bytes, checks):
    """返回 False 表示确定不含该查询词；True 表示可能命中。

    位图长度须为 <=BLOOM_BYTES 的 2 次幂（自适应档位）；空/非法长度一律返回 True（安全）。"""
    n = len(bloom_bytes) if bloom_bytes else 0
    if not n or not checks or n > BLOOM_BYTES or (n & (n - 1)):
        return True
    if n == BLOOM_BYTES:
        for bi, bm in checks:
            if not (bloom_bytes[bi] & bm):
                return False
        return True
    m = n - 1
    for bi, bm in checks:
        if not (bloom_bytes[bi & m] & bm):
            return False
    return True
