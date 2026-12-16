# -*- coding: utf-8 -*-
"""会话级轻量 3-gram/2-gram Bloom Filter（4 KB/会话，零写盘、零假阴性）。

设计要点：
- 仅提取 `[a-z0-9_]{3,}`（ASCII 3-gram）与 `[\\u4e00-\\u9fff]{2,}`（CJK 2-gram）；
- 只要查询词中包含至少一个 >=3 ASCII 或 >=2 CJK 连续段，该段的所有 n-gram
  必然在包含它的任意原文里出现过 -> 数学上保证零假阴性；
- 哈希用确定性的 zlib.crc32（不依赖 Python 进程随机 hash seed），可安全跨
  spawn 子进程 pickle；
- 每个会话固定 4096 B（32,768 bit），298 个会话总计约 1.2 MB 常驻内存，
  换来 /find 与 /search 对 SQLite（Antigravity/ZCode）及 .zst（DSH）等无法
  mmap 预筛的外部源也能在 0.1 ms 内跳过 80-95% 不相关会话。
"""

import re
import zlib

BLOOM_BYTES = 4096
_BLOOM_BITS = BLOOM_BYTES * 8
_MASK = _BLOOM_BITS - 1
_RUN_RE = re.compile(r"[a-z0-9_]{3,}|[\u4e00-\u9fff]{2,}")


def _gram_hashes(g_bytes):
    h1 = zlib.crc32(g_bytes) & _MASK
    h2 = zlib.crc32(g_bytes, 0x9E3779B1) & _MASK
    return h1, h2


class BloomBuilder(object):
    """单会话构建器：按词去重，避免重复文本反复做 n-gram 哈希。"""
    __slots__ = ("_buf", "_seen", "_grams")

    def __init__(self, keep_grams=False):
        self._buf = bytearray(BLOOM_BYTES)
        self._seen = set()
        self._grams = set() if keep_grams else None

    def add(self, text):
        if not text:
            return
        low = text.lower()
        seen = self._seen
        runs = set(_RUN_RE.findall(low))
        if not runs:
            return
        new_runs = runs - seen
        if not new_runs:
            return
        seen.update(new_runs)
        buf = self._buf
        grams = self._grams
        crc32 = zlib.crc32
        mask = _MASK
        for run in new_runs:
            if ord(run[0]) < 128:
                raw = run.encode("ascii")
                n = len(raw) - 2
                for i in range(n):
                    g = raw[i:i + 3]
                    if grams is not None:
                        grams.add(g)
                    h1 = crc32(g) & mask
                    h2 = crc32(g, 0x9E3779B1) & mask
                    buf[h1 >> 3] |= 1 << (h1 & 7)
                    buf[h2 >> 3] |= 1 << (h2 & 7)
            else:
                n = len(run) - 1
                for i in range(n):
                    g = run[i:i + 2].encode("utf-8")
                    if grams is not None:
                        grams.add(g)
                    h1 = crc32(g) & mask
                    h2 = crc32(g, 0x9E3779B1) & mask
                    buf[h1 >> 3] |= 1 << (h1 & 7)
                    buf[h2 >> 3] |= 1 << (h2 & 7)

    def finish(self):
        return bytes(self._buf)

    def grams(self):
        return self._grams if self._grams is not None else ()


def query_grams(term):
    """提取查询词对应的唯一 n-gram 字节串列表（ASCII 3-gram + CJK 2-gram）。"""
    if not term:
        return ()
    runs = _RUN_RE.findall(term.lower())
    if not runs:
        return ()
    out = []
    seen = set()
    for run in runs:
        if ord(run[0]) < 128:
            raw = run.encode("ascii")
            for i in range(len(raw) - 2):
                g = raw[i:i + 3]
                if g not in seen:
                    seen.add(g)
                    out.append(g)
        else:
            for i in range(len(run) - 1):
                g = run[i:i + 2].encode("utf-8")
                if g not in seen:
                    seen.add(g)
                    out.append(g)
    return tuple(out)


def query_checks(term):
    """提取查询词对应的 (byte_index, bit_mask) 列表；不可筛选时返回空元组。"""
    if not term:
        return ()
    runs = _RUN_RE.findall(term.lower())
    if not runs:
        return ()
    checks = []
    seen = set()
    crc32 = zlib.crc32
    mask = _MASK
    for run in runs:
        if ord(run[0]) < 128:
            raw = run.encode("ascii")
            for i in range(len(raw) - 2):
                g = raw[i:i + 3]
                if g in seen:
                    continue
                seen.add(g)
                h1 = crc32(g) & mask
                h2 = crc32(g, 0x9E3779B1) & mask
                checks.append((h1 >> 3, 1 << (h1 & 7)))
                checks.append((h2 >> 3, 1 << (h2 & 7)))
        else:
            for i in range(len(run) - 1):
                g = run[i:i + 2].encode("utf-8")
                if g in seen:
                    continue
                seen.add(g)
                h1 = crc32(g) & mask
                h2 = crc32(g, 0x9E3779B1) & mask
                checks.append((h1 >> 3, 1 << (h1 & 7)))
                checks.append((h2 >> 3, 1 << (h2 & 7)))
    return tuple(checks)


def may_contain(bloom_bytes, checks):
    """返回 False 表示确定不含该查询词；True 表示可能命中。"""
    if not bloom_bytes or not checks or len(bloom_bytes) != BLOOM_BYTES:
        return True
    for bi, bm in checks:
        if not (bloom_bytes[bi] & bm):
            return False
    return True
