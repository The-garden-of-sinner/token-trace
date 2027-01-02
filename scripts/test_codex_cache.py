"""用临时 rollout 和独立进程检查 Codex 两阶段建库、重启和增量刷新。"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.test_codex_turns import message, record, rollout


def usage(n):
    return record("token_usage_record", turn_id="a", usage={"input_tokens": n})


def append(path):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(usage(30)) + "\n")


def probe():
    import gen_trace as G
    from core import index_cache as cache
    from core.privacy import PrivacyRules
    from sources import antigravity, codex

    cache.set_privacy_fn(PrivacyRules(sessions={"codex-private": True}).enabled)
    if not cache.configure("index.sqlite", mode=os.environ["CACHE_MODE"],
                           save_index=os.environ["SAVE_INDEX"] == "1"):
        raise RuntimeError(cache.last_error())
    try:
        warm = cache.has_warm_data()
        with patch.object(codex, "parse_one", wraps=codex.parse_one) as parse, \
                patch.object(antigravity, "scan_one", wraps=antigravity.scan_one) as ag_scan, \
                patch.object(G, "_ext_digest_worker", wraps=G._ext_digest_worker) as digest:
            if not warm:
                G.scan_all(light=True)
                if cache.has_warm_data():
                    raise AssertionError("轻索引应将文件缓存留到全量阶段写入")
                if os.environ.get("APPEND_DURING_SCAN"):
                    append(Path(os.environ["APPEND_DURING_SCAN"]))
            index = G.scan_all()
        if os.environ.get("RUN_SYNC_NOW") == "1":
            import trace_server as T
            T.STORE._replace_index_locked(index)
            T._sync_disk_cache_now()
        print(json.dumps(dict(warm=warm, parsed=[Path(c.args[0]).name for c in parse.call_args_list],
                              ag_scanned=ag_scan.call_count,
                              digested=[c.args[0]["id"] for c in digest.call_args_list],
                              totals={s["id"]: s["pin"] for s in index})))
    finally:
        cache.close()


class CodexCache(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.logs = self.home / "codex" / "sessions" / "2026" / "12" / "29"
        self.logs.mkdir(parents=True)
        self.main = self.logs / "rollout-main.jsonl"
        self.other = self.logs / "rollout-other.jsonl"
        self.main.write_bytes(rollout([message("request", role="user"), usage(10), usage(20)]))
        self.other.write_bytes(rollout([usage(10)]))
        with closing(sqlite3.connect(self.home / "workbuddy.db")) as con:
            con.execute("CREATE TABLE sessions(id, cwd, title, custom_title, model)")

    def scan(self, mode="auto", append_during=False, save_index=True, run_sync=False):
        env = dict(os.environ, HOME=str(self.home), WORKBUDDY_HOME=str(self.home),
                   CODEX_HOME=str(self.home / "codex"), ZCODE_HOME=str(self.home / "zc"),
                   AG_HOME=str(self.home / "ag"), DSH_HOME=str(self.home / "dsh"),
                   OPENCODE_HOME=str(self.home / "opencode"),
                   TRACE_NO_PARALLEL="1", CACHE_MODE=mode, SAVE_INDEX=str(int(save_index)),
                   RUN_SYNC_NOW="1" if run_sync else "",
                   APPEND_DURING_SCAN=str(self.main) if append_during else "")
        output = subprocess.check_output(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--probe"],
            cwd=self.home, env=env, timeout=30)
        return json.loads(output)

    def _add_ag_db(self):
        ag_dir = self.home / "ag" / "conversations"
        ag_dir.mkdir(parents=True, exist_ok=True)
        dbf = ag_dir / "ag-sample.db"
        with closing(sqlite3.connect(dbf)) as con:
            con.execute("CREATE TABLE gen_metadata(idx INTEGER PRIMARY KEY, data BLOB)")
            con.execute("CREATE TABLE steps(idx INTEGER PRIMARY KEY, step_type INTEGER, metadata BLOB, step_payload BLOB)")
            con.execute("CREATE TABLE trajectory_metadata_blob(id TEXT PRIMARY KEY, data BLOB)")
            con.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (b"file:///work/ag",))
            con.execute("INSERT INTO steps VALUES (0, 14, ?, ?)", (b"", b"\x9a\x01\x07\x12\x05hello"))
            con.commit()

    def cached_files(self):
        with closing(sqlite3.connect(self.home / "index.sqlite")) as con:
            return {Path(p).name for p, in con.execute("SELECT path FROM ext_codex_files")}

    def sid_scopes(self):
        with closing(sqlite3.connect(self.home / "index.sqlite")) as con:
            return dict(con.execute("SELECT sid, scope FROM sid_map"))

    def test_codex_ngram_scope_persists_as_blocks_across_restart(self):
        first = self.scan()
        scopes = self.sid_scopes()
        self.assertTrue(scopes)
        self.assertEqual(set(scopes.values()), {"blocks"})
        self.assertTrue(all(sid.startswith("codex-") for sid in scopes))
        again = self.scan()
        self.assertEqual((again["warm"], again["parsed"], again["digested"], again["totals"]),
                         (True, [], [], first["totals"]))
        self.assertEqual(set(self.sid_scopes().values()), {"blocks"})

    def test_restart_reuses_all_parts_and_only_updates_changed_file(self):
        first = self.scan()
        self.assertFalse(first["warm"])
        self.assertEqual(first["totals"], {"codex-sample": 30})
        self.assertEqual(self.cached_files(), {self.main.name, self.other.name})
        again = self.scan()
        self.assertEqual((again["warm"], again["parsed"], again["digested"], again["totals"]),
                         (True, [], [], first["totals"]))
        append(self.main)
        updated = self.scan()
        self.assertEqual((updated["warm"], updated["parsed"], updated["digested"], updated["totals"]),
                         (True, [self.main.name], ["codex-sample"], {"codex-sample": 60}))
        self.assertEqual(self.scan("readonly")["parsed"], [])

    def test_append_between_phases_keeps_unchanged_part_and_latest_signature(self):
        self.assertEqual(self.scan(append_during=True)["totals"], {"codex-sample": 60})
        again = self.scan()
        self.assertEqual((again["warm"], again["parsed"], again["digested"], again["totals"]),
                         (True, [], [], {"codex-sample": 60}))

    def test_mixed_codex_and_non_codex_ext_bundle_reuse(self):
        self._add_ag_db()
        first = self.scan()
        self.assertEqual(first["ag_scanned"], 1)
        self.assertIn("antigravity-ag-sample", first["totals"])
        warm = self.scan(run_sync=True)
        self.assertTrue(warm["warm"])
        self.assertEqual((warm["parsed"], warm["ag_scanned"], warm["digested"]), ([], 0, []))
        from core import index_cache as cache
        with closing(sqlite3.connect(self.home / "index.sqlite")) as con:
            blob = con.execute("SELECT payload FROM ext_bundle WHERE key='ext'").fetchone()[0]
        ext_rows = cache._unpack(blob)
        self.assertTrue(ext_rows)
        self.assertTrue(all(r.get("src") != "codex" for r in ext_rows))
        append(self.main)
        after_cx_append = self.scan()
        self.assertEqual(after_cx_append["parsed"], [self.main.name])
        self.assertEqual(after_cx_append["ag_scanned"], 0)
        self.assertEqual(after_cx_append["totals"]["codex-sample"], 60)

    def test_repair_existing_digest_only_cache(self):
        self.scan()
        with closing(sqlite3.connect(self.home / "index.sqlite")) as con:
            con.execute("DELETE FROM ext_codex_files")
            con.commit()
        repair = self.scan()
        self.assertFalse(repair["warm"])
        self.assertEqual(repair["digested"], [])
        again = self.scan()
        self.assertEqual((again["warm"], again["parsed"], again["digested"], again["totals"]),
                         (True, [], [], repair["totals"]))

    def test_deferred_writes_respect_lazy_mode_and_privacy(self):
        (self.logs / "rollout-private.jsonl").write_bytes(rollout([usage(10)], sid="private"))
        self.scan("lazy")
        self.assertEqual(self.cached_files(), set())
        self.scan("readonly")
        self.assertEqual(self.cached_files(), set())
        self.scan(save_index=False)
        self.assertEqual(self.cached_files(), set())
        self.scan()
        self.assertEqual(self.cached_files(), {self.main.name, self.other.name})
        self.assertEqual(self.scan()["parsed"], ["rollout-private.jsonl"])

    def test_adaptive_posting_blob_sparse_and_dense_roundtrip(self):
        from core import index_cache as cache
        # 稀疏编码（单命中高 id 只占 5 B，而非 439 B 位图）
        sparse_ids = [3500]
        sb = cache._encode_posting_ids(sparse_ids)
        self.assertEqual(sb[:1], b"\x01")
        self.assertEqual(len(sb), 5)
        self.assertEqual(cache._decode_posting_mask(sb), 1 << 3500)
        self.assertEqual(cache._encode_posting_mask(1 << 3500), sb)
        # 稠密编码回退位图
        dense_ids = list(range(0, 200))
        db = cache._encode_posting_ids(dense_ids)
        self.assertEqual(db[:1], b"\x00")
        dmask = cache._decode_posting_mask(db)
        self.assertEqual(dmask, cache._ids_to_mask(dense_ids))
        self.assertEqual(cache._encode_posting_mask(dmask), db)
        # 边界 sid_id=0 与空集合
        z = cache._encode_posting_ids([0])
        self.assertEqual(cache._decode_posting_mask(z), 1)
        self.assertEqual(cache._encode_posting_mask(0), b"")
        # 全库写入 + 增删交集
        self.scan()
        with closing(sqlite3.connect(self.home / "index.sqlite")) as con:
            rows = con.execute("SELECT sids FROM gram_postings LIMIT 20").fetchall()
            self.assertTrue(all(r[0][:1] in (b"\x00", b"\x01") for r in rows if r[0]))


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        probe()
    else:
        unittest.main()
