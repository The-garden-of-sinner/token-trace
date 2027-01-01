"""Verify server/scans.py source-aware worker memory model and LPT dispatch."""
from concurrent.futures import Future
import os
import sys
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from server import scans  # noqa: E402

_MIB = 1024 * 1024


class _FakeG:
    def __init__(self, cpu=8, can_spawn=True):
        self._cpu = cpu
        self._can_spawn = can_spawn

    def _can_spawn_pool(self):
        return self._can_spawn

    def _cpu_workers(self):
        return self._cpu

    def _mp_ctx(self):
        return None


class _FakeStore:
    def is_cached(self, sid):
        return False

    def has_metrics(self, s, cache, options):
        return False


class _FakeHost:
    def __init__(self, cpu=8):
        self.G = _FakeG(cpu=cpu)
        self.STORE = _FakeStore()


class _RecordingPool:
    def __init__(self, count, *, fail_ids=()):
        self.count = count
        self.submitted = []
        self.fail_ids = set(fail_ids)
        self.shutdown_called = False

    def submit(self, fn, analyze, small, options, tokens):
        sid = small["id"]
        self.submitted.append(sid)
        fut = Future()
        if sid in self.fail_ids:
            fut.set_exception(RuntimeError("boom"))
        else:
            fut.set_result(("pool", sid))
        return fut

    def shutdown(self):
        self.shutdown_called = True


def _session(sid, mib, *, src="codex", file_name=None, path=None):
    if file_name is None:
        ext = ".jsonl.zstd" if src == "dsh" else ".jsonl"
        file_name = "/tmp/%s%s" % (sid, ext)
    if path is None:
        path = file_name
    return {
        "id": sid,
        "src": src,
        "file": file_name,
        "path": path,
        "source_bytes": mib * _MIB,
    }


class ScansLptTest(unittest.TestCase):
    def test_codex_jsonl_251mb_parallelizes_at_3500mb(self):
        g = _FakeG(cpu=8)
        mixed = [
            _session("s1", 10),
            _session("s2", 10),
            _session("s3", 10),
            _session("big", 251),
        ]
        homo = [_session("b%d" % i, 251) for i in range(4)]
        rev_only = [dict(_rev=("codex", "a", (0, 251 * _MIB)))] * 4

        with patch.object(scans.memory, "live_available_mb", return_value=3500):
            self.assertEqual(scans._workers(g, mixed), 3)
            self.assertEqual(scans._workers(g, homo), 3)
            self.assertEqual(scans._workers(g, rev_only), 3)

        with patch.object(scans.memory, "live_available_mb", return_value=3584):
            self.assertEqual(scans._workers(g, mixed), 3)

        # Low-RAM guards stay intact.
        for low in (None, 0, 512, 1023):
            with patch.object(scans.memory, "live_available_mb", return_value=low):
                self.assertEqual(scans._workers(g, mixed), 0)

        # Conservative floor still blocks 251 MiB Codex parallelization on 1-2 GiB free RAM.
        for tight in (1024, 2048):
            with patch.object(scans.memory, "live_available_mb", return_value=tight):
                self.assertEqual(scans._workers(g, mixed), 0)

        # Job count and size thresholds remain intact.
        with patch.object(scans.memory, "live_available_mb", return_value=8192):
            self.assertEqual(scans._workers(g, mixed[:3]), 0)
            tiny = [_session("t%d" % i, 5) for i in range(4)]
            self.assertEqual(scans._workers(g, tiny), 0)
            win_edge = [_session("w%d" % i, 10) for i in range(4)]
            with patch.object(scans.os, "name", "posix"):
                self.assertEqual(scans._workers(g, win_edge), 2)
            with patch.object(scans.os, "name", "nt"):
                self.assertEqual(scans._workers(g, win_edge), 0)

    def test_compressed_and_workbuddy_stay_conservative(self):
        g = _FakeG(cpu=8)
        zst = [_session("z%d" % i, 251, file_name="/tmp/z%d.jsonl.zst" % i) for i in range(4)]
        zst_path = [_session("zp%d" % i, 251, file_name="rollout.bin",
                             path="/tmp/zp%d.jsonl.zst" % i) for i in range(4)]
        dsh_named = [_session("d%d" % i, 251, src="dsh") for i in range(4)]
        dsh_rev = [dict(_rev=("dsh", "x", (0, 251 * _MIB)))] * 4
        wb = [_session("w%d" % i, 251, src="workbuddy") for i in range(4)]
        mixed_zst = [
            _session("c1", 10),
            _session("c2", 10),
            _session("c3", 10),
            _session("zbig", 251, file_name="/tmp/zbig.jsonl.zst"),
        ]

        with patch.object(scans.memory, "live_available_mb", return_value=3584):
            self.assertEqual(scans._workers(g, zst), 0)
            self.assertEqual(scans._workers(g, zst_path), 0)
            self.assertEqual(scans._workers(g, dsh_named), 0)
            self.assertEqual(scans._workers(g, dsh_rev), 0)
            self.assertEqual(scans._workers(g, wb), 0)
            self.assertEqual(scans._workers(g, mixed_zst), 0)

        with patch.object(scans.memory, "live_available_mb", return_value=5000):
            self.assertEqual(scans._workers(g, zst), 2)

    def test_lpt_submits_biggest_first_and_preserves_order(self):
        host = _FakeHost(cpu=8)
        sessions = [
            _session("small1", 10),
            _session("small2", 5),
            _session("mid", 50),
            _session("small3", 10),
            _session("big", 251),
        ]
        created = []

        def make_pool(count, **kw):
            pool = _RecordingPool(count)
            created.append(pool)
            return pool

        progress = []
        token = scans.PROGRESS.set(lambda done, total: progress.append((done, total)))
        try:
            with patch.object(scans.memory, "live_available_mb", return_value=3500), \
                    patch("concurrent.futures.ProcessPoolExecutor", side_effect=make_pool):
                with scans.prefetch(host, sessions, None, None) as resolve:
                    results = [resolve(s, lambda sid=s["id"]: ("local", sid))
                               for s in scans.tracked(sessions)]
        finally:
            scans.PROGRESS.reset(token)

        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].count, 3)
        self.assertEqual(created[0].submitted, ["big", "mid", "small1", "small3", "small2"])
        self.assertEqual(results, [("pool", s["id"]) for s in sessions])
        self.assertEqual(progress, [(0, 5), (1, 5), (2, 5), (3, 5), (4, 5), (5, 5)])
        self.assertTrue(created[0].shutdown_called)
        self.assertFalse(scans._POOL_SLOT.locked())

    def test_lpt_mixed_sources_weights_compressed_above_raw(self):
        host = _FakeHost(cpu=8)
        sessions = [
            _session("agy200", 200, src="antigravity"),
            _session("cx150", 150, src="codex"),
            _session("zst100", 100, src="codex", file_name="/tmp/zst100.jsonl.zst"),
            _session("wb120", 120, src="workbuddy"),
        ]
        created = []

        def make_pool(count, **kw):
            pool = _RecordingPool(count)
            created.append(pool)
            return pool

        with patch.object(scans.memory, "live_available_mb", return_value=8192), \
                patch("concurrent.futures.ProcessPoolExecutor", side_effect=make_pool):
            with scans.prefetch(host, sessions, None, None) as resolve:
                results = [resolve(s, lambda sid=s["id"]: ("local", sid)) for s in sessions]

        # Weights: zst100=900, cx150=450, wb120=360, agy200=200.
        self.assertEqual(created[0].submitted, ["zst100", "cx150", "wb120", "agy200"])
        self.assertEqual(results, [("pool", "agy200"), ("pool", "cx150"),
                                   ("pool", "zst100"), ("pool", "wb120")])

    def test_lpt_backpressure_skips_locally_consumed_and_falls_back(self):
        host = _FakeHost(cpu=8)
        smalls = [_session("s%d" % i, 1) for i in range(10)]
        bigs = [_session("b%d" % i, 251) for i in range(6)]
        sessions = smalls + bigs
        created = []

        def make_pool(count, **kw):
            pool = _RecordingPool(count, fail_ids={"b1"})
            created.append(pool)
            return pool

        with patch.object(scans, "_workers", return_value=2), \
                patch("concurrent.futures.ProcessPoolExecutor", side_effect=make_pool):
            with scans.prefetch(host, sessions, None, None) as resolve:
                results = [resolve(s, lambda sid=s["id"]: ("local", sid)) for s in sessions]

        # count=2 => pending cap 4: b0..b3 submitted first; s0..s9 resolved locally while
        # pending is full; when b0..b3 pop, b4..b5 submit and s0..s9 are never redundantly submitted.
        self.assertEqual(created[0].submitted, ["b0", "b1", "b2", "b3", "b4", "b5"])
        expected = [("local", "s%d" % i) for i in range(10)] + [
            ("pool", "b0"),
            ("local", "b1"),
            ("pool", "b2"),
            ("pool", "b3"),
            ("pool", "b4"),
            ("pool", "b5"),
        ]
        self.assertEqual(results, expected)
        self.assertTrue(created[0].shutdown_called)
        self.assertFalse(scans._POOL_SLOT.locked())


if __name__ == "__main__":
    unittest.main()
