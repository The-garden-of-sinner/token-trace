# -*- coding: utf-8 -*-
"""自适应 Bloom 位图（1/4/16 KiB）测试：零假阴性、与 16 KiB 基线的折叠一致性、小会话字节缩减。

运行：python3 -B scripts/test_bloom_adaptive.py [--bench]
"""
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from core import bloom as bl  # noqa: E402

_ALPHA = "abcdefghijklmnopqrstuvwxyz0123456789_"


def _words(rng, n, lo=3, hi=9):
    return ["".join(rng.choice(_ALPHA) for _ in range(rng.randint(lo, hi))) for _ in range(n)]


def _build(words, keep_grams=False):
    bb = bl.BloomBuilder(keep_grams=keep_grams)
    bb.add(" ".join(words))
    return bb


def _ref_16k(u32s):
    """旧实现：固定 16 KiB 位图。"""
    buf = bytearray(bl.BLOOM_BYTES)
    mask = bl.BLOOM_BYTES * 8 - 1
    for h in u32s:
        for i in (h & mask, ((h * 0x9E3779B1) >> 15) & mask):
            buf[i >> 3] |= 1 << (i & 7)
    return bytes(buf)


class AdaptiveBloomTest(unittest.TestCase):
    def test_tier_selection(self):
        self.assertEqual(bl.bloom_size_for(0), 1024)
        self.assertEqual(bl.bloom_size_for(512), 1024)
        self.assertEqual(bl.bloom_size_for(513), 4096)
        self.assertEqual(bl.bloom_size_for(2048), 4096)
        self.assertEqual(bl.bloom_size_for(2049), 16384)
        self.assertEqual(bl.bloom_size_for(bl.GRAM_CAP), 16384)

    def test_sizes_are_pow2_and_small_sessions_shrink(self):
        rng = random.Random(1)
        sizes = set()
        for nwords in (5, 100, 400, 1500, 6000):
            bf = _build(_words(rng, nwords)).finish()
            self.assertIn(len(bf), (1024, 4096, 16384))
            sizes.add(len(bf))
        self.assertEqual(sizes, {1024, 4096, 16384})
        tiny = _build(["hello", "world"]).finish()
        self.assertEqual(len(tiny), 1024)
        self.assertEqual(len(bl.bloom_from_raw_bytes(b"")), 1024)

    def test_zero_false_negatives_all_tiers(self):
        rng = random.Random(7)
        for nwords in (3, 50, 300, 900, 3000, 9000):
            words = _words(rng, nwords, 3, 12)
            bf = _build(words).finish()
            for w in words:
                self.assertTrue(bl.may_contain(bf, bl.query_checks(w)), (nwords, w))
                self.assertTrue(bl.may_contain(bf, bl.query_checks(w.upper())), (nwords, w))
            # 子串查询（任意 >=3 的 gram 窗口）同样必须命中
            for w in words[:200]:
                if len(w) >= 5:
                    sub = w[1:-1]
                    self.assertTrue(bl.may_contain(bf, bl.query_checks(sub)), (nwords, sub))
            # 原始字节路径
            bf2 = bl.bloom_from_raw_bytes((" ".join(words)).encode())
            for w in words:
                self.assertTrue(bl.may_contain(bf2, bl.query_checks(w)), (nwords, w))

    def test_zero_false_negatives_cjk(self):
        text = "你好世界这是一个测试会话 hello"
        bf = _build([text]).finish()
        self.assertEqual(len(bf), 1024)
        for q in ("你好", "世界这是", "测试会话", "hello"):
            self.assertTrue(bl.may_contain(bf, bl.query_checks(q)), q)
        bf2 = bl.bloom_from_raw_bytes(text.encode("utf-8"))
        for q in ("你好", "世界这是", "测试会话", "hello"):
            self.assertTrue(bl.may_contain(bf2, bl.query_checks(q)), q)

    def test_fold_parity_with_16k_baseline(self):
        """小档位图 == 16 KiB 基线位图按 (i & (m-1)) 折叠：同一 gram 集合置位完全一致。"""
        rng = random.Random(11)
        for nwords in (20, 200, 1200):
            bb = _build(_words(rng, nwords), keep_grams=True)
            bf = bb.finish()
            packed = bb.grams_u32()
            from array import array
            arr = array("I")
            arr.frombytes(packed)
            ref = _ref_16k(arr)
            n = len(bf)
            folded = bytearray(n)
            for bi, b in enumerate(ref):
                folded[bi & (n - 1)] |= b
            self.assertEqual(bytes(folded), bf, nwords)
            # 固定查询下，自适应位图的判定只能比基线更宽松（更多 True），绝不会更严格
            for _ in range(300):
                q = "".join(rng.choice(_ALPHA) for _ in range(rng.randint(3, 8)))
                chk = bl.query_checks(q)
                if bl.may_contain(ref, chk):
                    self.assertTrue(bl.may_contain(bf, chk), q)
            # grams_u32 格式保持不变：有序 uint32
            self.assertEqual(list(arr), sorted(arr))

    def test_saturation_is_full_ff_and_safe(self):
        rng = random.Random(3)
        big = " ".join(_words(rng, 60000, 6, 12))
        bf = bl.bloom_from_raw_bytes(big.encode())
        self.assertEqual(bf, b"\xff" * bl.BLOOM_BYTES)
        self.assertTrue(bl.may_contain(bf, bl.query_checks("neverpresent")))
        bb = bl.BloomBuilder()
        bb.add(big)
        self.assertEqual(bb.finish(), b"\xff" * bl.BLOOM_BYTES)
        bf_k = bl.bloom_from_raw_bytes(big.encode(), keep_grams=False)
        self.assertEqual(bf_k, b"\xff" * bl.BLOOM_BYTES)
        # 任意 2 次幂全 1 位图恒 True
        for size in (1024, 4096, 16384):
            self.assertTrue(bl.may_contain(b"\xff" * size, bl.query_checks("zzzqqq")))

    def test_may_contain_contract_edges(self):
        chk = bl.query_checks("abcdef")
        self.assertTrue(bl.may_contain(b"", chk))
        self.assertTrue(bl.may_contain(None, chk))
        self.assertTrue(bl.may_contain(bytes(1024), ()))          # 无可筛 gram
        self.assertTrue(bl.may_contain(bytes(3000), chk))         # 非 2 次幂 -> 安全 True
        self.assertTrue(bl.may_contain(bytes(32768), chk))        # 超过最大档 -> 安全 True
        for size in (1024, 4096, 16384):                          # 空位图 -> 确定不含
            self.assertFalse(bl.may_contain(bytes(size), chk))
        self.assertEqual(bl.query_checks("ab"), ())

    def test_fpr_reasonable(self):
        rng = random.Random(5)
        for nwords, limit in ((60, 0.03), (250, 0.03), (1500, 0.03)):
            words = _words(rng, nwords, 5, 10)
            bf = _build(words).finish()
            present = set(words)
            fp = tot = 0
            for _ in range(4000):
                q = "".join(rng.choice(_ALPHA) for _ in range(3))
                tot += 1
                # 单 3-gram 查询（最坏情形）：FPR 仅对不在会话里的 gram 统计
                if not any(q in w for w in present) and bl.may_contain(bf, bl.query_checks(q)):
                    fp += 1
            self.assertLess(fp / tot, limit, (nwords, len(bf), fp / tot))


def _bench():
    rng = random.Random(42)
    print("%-22s %8s %9s %9s %8s" % ("session", "grams", "before_B", "after_B", "saving"))
    tb = ta = 0
    for label, nwords in (("tiny(10 words)", 10), ("small(100)", 100), ("small(400)", 400),
                          ("medium(1.5k)", 1500), ("medium(5k)", 5000),
                          ("large(30k)", 30000), ("huge(50k grams)", 80000)):
        text = " ".join(_words(rng, nwords, 4, 12))
        bb = bl.BloomBuilder(keep_grams=True)
        bb.add(text)
        bf = bb.finish()
        g = bb.grams_u32()
        ng = len(g) // 4 if g else -1
        print("%-22s %8d %9d %9d %7.1f%%" % (label, ng, bl.BLOOM_BYTES, len(bf),
                                            100.0 * (1 - len(bf) / bl.BLOOM_BYTES)))
        tb += bl.BLOOM_BYTES
        ta += len(bf)
    print("%-22s %8s %9d %9d %7.1f%%" % ("TOTAL", "", tb, ta, 100.0 * (1 - ta / tb)))
    # 典型 1000 个会话混合：70% 小 / 25% 中 / 5% 大
    mix = 700 * 1024 + 250 * 4096 + 50 * 16384
    print("assumed 1000-session mix (70/25/5%% small/mid/large, analytic): before=%d B, after=%d B (%.1f%% smaller)" % (
        1000 * bl.BLOOM_BYTES, mix, 100.0 * (1 - mix / (1000 * bl.BLOOM_BYTES))))


if __name__ == "__main__":
    if "--bench" in sys.argv:
        sys.argv.remove("--bench")
        _bench()
    else:
        unittest.main()
