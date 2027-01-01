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
    from sources import codex

    cache.set_privacy_fn(PrivacyRules(sessions={"codex-private": True}).enabled)
    if not cache.configure("index.sqlite", mode=os.environ["CACHE_MODE"],
                           save_index=os.environ["SAVE_INDEX"] == "1"):
        raise RuntimeError(cache.last_error())
    try:
        warm = cache.has_warm_data()
        with patch.object(codex, "parse_one", wraps=codex.parse_one) as parse, \
                patch.object(G, "_ext_digest_worker", wraps=G._ext_digest_worker) as digest:
            if not warm:
                G.scan_all(light=True)
                if cache.has_warm_data():
                    raise AssertionError("轻索引应将文件缓存留到全量阶段写入")
                if os.environ.get("APPEND_DURING_SCAN"):
                    append(Path(os.environ["APPEND_DURING_SCAN"]))
            index = G.scan_all()
        print(json.dumps(dict(warm=warm, parsed=[Path(c.args[0]).name for c in parse.call_args_list],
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

    def scan(self, mode="auto", append_during=False, save_index=True):
        env = dict(os.environ, HOME=str(self.home), WORKBUDDY_HOME=str(self.home),
                   CODEX_HOME=str(self.home / "codex"), ZCODE_HOME=str(self.home / "zc"),
                   AG_HOME=str(self.home / "ag"), DSH_HOME=str(self.home / "dsh"),
                   TRACE_NO_PARALLEL="1", CACHE_MODE=mode, SAVE_INDEX=str(int(save_index)),
                   APPEND_DURING_SCAN=str(self.main) if append_during else "")
        output = subprocess.check_output(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--probe"],
            cwd=self.home, env=env, timeout=30)
        return json.loads(output)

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
        self.assertEqual(self.scan(), dict(warm=True, parsed=[], digested=[], totals=first["totals"]))
        self.assertEqual(set(self.sid_scopes().values()), {"blocks"})

    def test_restart_reuses_all_parts_and_only_updates_changed_file(self):
        first = self.scan()
        self.assertFalse(first["warm"])
        self.assertEqual(first["totals"], {"codex-sample": 30})
        self.assertEqual(self.cached_files(), {self.main.name, self.other.name})
        self.assertEqual(self.scan(), dict(warm=True, parsed=[], digested=[], totals=first["totals"]))
        append(self.main)
        self.assertEqual(self.scan(), dict(warm=True, parsed=[self.main.name],
                                          digested=["codex-sample"], totals={"codex-sample": 60}))
        self.assertEqual(self.scan("readonly")["parsed"], [])

    def test_append_between_phases_keeps_unchanged_part_and_latest_signature(self):
        self.assertEqual(self.scan(append_during=True)["totals"], {"codex-sample": 60})
        self.assertEqual(self.scan(), dict(warm=True, parsed=[], digested=[],
                                          totals={"codex-sample": 60}))

    def test_repair_existing_digest_only_cache(self):
        self.scan()
        with closing(sqlite3.connect(self.home / "index.sqlite")) as con:
            con.execute("DELETE FROM ext_codex_files")
            con.commit()
        repair = self.scan()
        self.assertFalse(repair["warm"])
        self.assertEqual(repair["digested"], [])
        self.assertEqual(self.scan(), dict(warm=True, parsed=[], digested=[], totals=repair["totals"]))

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


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        probe()
    else:
        unittest.main()
