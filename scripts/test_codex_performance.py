"""Codex 无磁盘缓存路径。用隔离样本验证输出和重复工作，不设机器相关的时间阈值。"""
from contextlib import closing, ExitStack
import ctypes
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import trace_server as T
from core import bloom
from scripts.handoff_cases import edit, sample, shell
from scripts.test_codex_turns import message, record, rollout
from scripts.test_turn_status import begin, done
from server import codex_runs, handoff, history, retrieval, turn_status
from sources import _zstd, bridge, codex


class CodexPaths(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.logs = root / "sessions" / "2026" / "12" / "26"
        self.logs.mkdir(parents=True)
        with closing(sqlite3.connect(root / "workbuddy.db")) as con:
            con.execute("CREATE TABLE sessions(id, cwd, title, custom_title, model)")
        stack.enter_context(patch.dict(os.environ, WORKBUDDY_HOME=str(root), TRACE_NO_PARALLEL="1",
                                      TRACE_NO_ROWS="", TRACE_NO_PREFILTER="", TRACE_NO_LINESCAN="",
                                      TRACE_NO_EXTSCAN="", TRACE_INDEX_CACHE=""))
        stack.enter_context(patch.object(codex, "CODEX_HOME", str(root)))
        stack.enter_context(patch.object(bridge, "source_sigs",
                                         side_effect=lambda: {"codex": codex.session_file_sigs()}))
        stack.enter_context(patch.object(T, "FIRST_HOME", threading.Event()))
        stack.enter_context(patch.object(T, "LIGHT_OFF", False))
        stack.enter_context(patch.object(T, "STORE", T.Store()))
        self.assertFalse(T._IC.enabled())
        self.addCleanup(self.finish_scan)

    def finish_scan(self):
        T.FIRST_HOME.set()
        if T.STORE._deep_thread:
            T.STORE._deep_thread.join(timeout=10)
            self.assertFalse(T.STORE._deep_thread.is_alive())

    def write(self, name, events):
        path = self.logs / ("rollout-" + name + ".jsonl")
        path.write_bytes(rollout(events, name))
        return path

    def test_pinned_wait_rechecks_each_target(self):
        self.write("one", begin("A"))
        self.write("two", begin("B"))
        a = turn_status.query(T.STORE, "codex-one", {})["meta"]["anchor"]
        b = turn_status.query(T.STORE, "codex-two", {})["meta"]["anchor"]
        self.write("two", begin("B") + done("B"))
        with patch.object(T.STORE, "fresh", wraps=T.STORE.fresh) as fresh:
            self.assertEqual(turn_status.query(T.STORE, "codex-one", {"turn": [a]})["data"]["status"],
                             "running")
            fresh.assert_not_called()
            doc = turn_status.query(T.STORE, "codex-two", {"turn": [b], "reply": ["1"]})
            self.assertEqual(doc["data"]["final_reply"], "answer-B")
            self.assertEqual(fresh.call_count, 1)
            self.write("third", begin("C"))
            turn_status.query(T.STORE, "codex-one", {"turn": [a]})
            self.assertEqual(fresh.call_count, 2)

    def test_handoff_refreshes_light_index_then_finishes_statistics(self):
        self.write("one", [message("first", "user")])
        q = {"ws": ["/project"], "ws_mode": ["here"], "fresh": ["1"]}
        with patch.object(T.G, "scan_all", wraps=T.G.scan_all) as scan:
            first = json.loads(T.api_route("/api/handoff", q)[2])
            self.assertEqual(first["data"]["mode"], "handoff")
            thread = T.STORE._deep_thread
            self.assertIsNotNone(thread)
            self.write("two", [message("second", "user")])
            again = json.loads(T.api_route("/api/handoff", q)[2])
            self.assertEqual(again["meta"]["matched_sessions"], 2)
            self.assertIs(thread, T.STORE._deep_thread)
            self.assertFalse(T.FIRST_HOME.is_set())
            self.assertTrue(all(c.kwargs.get("light") for c in scan.call_args_list))
            self.finish_scan()
            index = T.STORE.sessions()
            self.assertEqual(len(index), 2)
            self.assertTrue(all(s["digest"] for s in index))
            self.assertEqual(sum(not c.kwargs.get("light") for c in scan.call_args_list), 1)

    def test_light_recheck_evicts_removed_session(self):
        path = self.write("gone", [message("old message", "user")])
        store = T.STORE
        store.get("codex-gone")
        self.assertIn("codex-gone", store._cache)
        path.unlink()
        store.fresh(light_ok=True)
        self.assertNotIn("codex-gone", store._cache)
        with self.assertRaises(KeyError):
            store.get("codex-gone")

    def test_light_recheck_only_reads_changed_workbuddy_files(self):
        g = T.G
        root = g.data_dir()
        logs = root / "projects" / "project"
        logs.mkdir(parents=True)
        line = json.dumps(dict(type="function_call", name="Read", arguments="{}",
                               providerData=dict(rawUsage=dict(prompt_tokens=7)))) + "\n"
        a, b = logs / "a.jsonl", logs / "b.jsonl"
        for path in (a, b):
            path.write_text(line)

        def current():
            return {s["id"]: (s["ws"], s["title"], s["pin"]) for s in g.scan_all(light=True)}

        with patch.object(g, "_scan_light_file", wraps=g._scan_light_file) as read:
            first = current()
            self.assertEqual(current(), first)
            self.assertEqual(read.call_count, 2)
            with closing(sqlite3.connect(root/"workbuddy.db")) as con:
                con.execute("INSERT INTO sessions VALUES('a','/moved','renamed','','m')")
                con.commit()
            self.assertEqual(current()["a"], ("/moved", "renamed", 7))
            self.assertEqual(read.call_count, 2)
            a.write_text(line * 2)
            self.assertEqual(current()["a"][2], 14)
            self.assertEqual(read.call_count, 3)
            b.unlink()
            self.assertNotIn("b", current())
            self.assertNotIn(str(b), g._LIGHT_FILES)
        deep = g.scan_all()
        self.assertEqual(len(deep), 1)
        self.assertEqual(deep[0]["pin"], 14)
        self.assertIsNotNone(deep[0]["rows_c"])
        self.assertFalse(g._LIGHT_FILES)

    def test_large_antigravity_databases_have_separate_jobs(self):
        sizes = {str(i): i+1 for i in range(7)}
        sizes.update(medium=3 << 20, large=27 << 20)
        batches = list(T.G._agy_batches(sizes))
        self.assertEqual(batches[:2], [[("antigravity", "large")], [("antigravity", "medium")]])
        self.assertEqual([len(b) for b in batches], [1, 1, 4, 3])
        self.assertCountEqual([p for batch in batches for _, p in batch], sizes)

    def test_candidate_reason_and_last_action(self):
        d = sample(shell("unneeded", "text"), edit(), shell("pytest", "1 passed", 0),
                   ("read", {"file_path": "README.md"}, "text"))
        with patch.object(history, "operation", wraps=history.operation) as operation:
            item = handoff._candidate(d["s"], d["ctx"])
        self.assertEqual(item["last"], {"idx": 6, "label": "读取"})
        self.assertEqual(item["reason"], "有修改和验证记录")
        self.assertLess(operation.call_count, 4)

    def test_filtered_search_and_find_match_full_parse(self):
        rows = [
            message("Needle 中文", "user"),
            record("response_item", type="reasoning", text="Needle ignored"),
            record("response_item", type="function_call", name="exec_command",
                   arguments="a"*1600, call_id="x"),
            record("response_item", type="function_call_output", call_id="x", output="Needle 中文 Needle"),
            record("response_item", type="message", role="assistant",
                   content=[{"text": "Nee"}, {"text": "dle"}]),
            message("Needle " + "x"*1024 + " Needle"),
        ]
        path = self.write("test", rows)
        path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes().rstrip().replace(b"\n", b"\r\n"))
        index = T.STORE.sessions()

        def query(base, find, args):
            q = dict(q=["needle"], sort=["latest"], scope=["blocks"], per=["2"])
            q.update(args)
            out = retrieval.search(T, q, base, find=find)
            out["meta"].pop("scan_ms")
            return out

        for find, args in [(False, {}), (False, dict(group=["session"])),
                           (False, dict(kind=["tool_result"], snippet_chars=["12"])),
                           (False, dict(q=["中文"], time_by=["event"], to=["1990-01-01"])),
                           (True, dict(limit=["2"], offset=["1"]))]:
            with self.subTest(find=find, args=args):
                with patch.dict(os.environ, TRACE_NO_PREFILTER="1"):
                    expected = query(index, find, args)
                with patch.object(T.G, "build", side_effect=AssertionError("unexpected full parse")):
                    for base in (index, [dict(index[0], rows_b=None)]):
                        self.assertEqual(query(base, find, args), expected)
                    compressed = str(path) + ".zst"
                    Path(compressed).write_bytes(path.read_bytes())
                    st = os.stat(compressed)
                    s = dict(index[0], file=compressed,
                             _rev=("codex", compressed, (st.st_mtime_ns, st.st_size)))
                    with patch.object(codex, "_zlines", side_effect=lambda p: path.read_bytes().splitlines(True)):
                        self.assertEqual(query([s], find, args), expected)
        self.assertEqual(query(index, False, {})["data"][1]["idx"], 3)

    def test_slash_and_formatted_object_prefilter_match_full_parse(self):
        rows = [
            message("see src/app.py"),
            record("response_item", type="function_call_output", call_id="c1",
                   output={"ok": True, "path": "a/b"}),
            record("response_item", type="custom_tool_call", encrypted_content="e" * 800,
                   id="id1", status="completed", call_id="c2", name="apply_patch", input="***"),
            record("token_usage_record", usage={"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}),
        ]
        path = self.write("pref", rows)
        raw = path.read_bytes().replace(b"a/b", b"a\\/b").replace(b'{"ok": true', b'{"ok":true')
        path.write_bytes(raw)
        # Keep_ctx=False skips custom_tool_call even when encrypted_content pushes name past 512 B.
        with patch.object(codex, "_JDEC", wraps=codex._JDEC) as jdec:
            parsed = codex.parse(str(path), keep_ctx=False)
        self.assertEqual(parsed["calls"][0]["tool"], "apply_patch")
        self.assertEqual(parsed["calls"][0]["pin"], 10)
        self.assertEqual(jdec.call_count, 2)  # session_meta + token_usage_record only
        index = T.STORE.sessions()
        for term in ("src/app.py", "a/b", '"ok": true'):
            q = dict(q=[term], sort=["latest"], scope=["blocks"], per=["2"])
            with patch.dict(os.environ, TRACE_NO_PREFILTER="1"):
                expected = retrieval.search(T, q, index)
                expected["meta"].pop("scan_ms")
            with patch.object(T.G, "build", side_effect=AssertionError("unexpected full parse")):
                actual = retrieval.search(T, q, index)
                actual["meta"].pop("scan_ms")
            self.assertEqual(actual, expected, term)
            self.assertTrue(actual["data"], term)

        # Verify lean=True exact parity for list input_text outputs (len + est_tokens + bloom).
        list_rows = [
            record("response_item", type="custom_tool_call", call_id="l1", name="exec", input="echo hi"),
            record("response_item", type="custom_tool_call_output", call_id="l1", name="exec",
                   output=[{"type": "input_text", "text": "hello 中文 \"quoted\"\nline2"},
                           {"type": "input_text", "text": "world_token"}]),
        ]
        lp = self.write("lean", list_rows)
        bb = bloom.BloomBuilder()
        full_r = codex.parse(str(lp), keep_ctx=True, tokens=True, lean=False)
        lean_r = codex.parse(str(lp), keep_ctx=True, tokens=True, lean=True, bloom=bb)
        self.assertEqual([(b["n"], b["e"]) for b in lean_r["ctx"]],
                         [(b["n"], b["e"]) for b in full_r["ctx"]])
        bf = bb.finish()
        for tok in ("world_token", "中文", "input_text", "nline2"):
            self.assertTrue(bloom.may_contain(bf, bloom.query_checks(tok)), tok)
        self.assertEqual(codex.peek_sid(str(lp)), "lean")

        # 真实平台注入标签/前缀归为 injected 且不清空 pending；用户问答回执保留为 user。
        inj_rows = [
            record("response_item", type="function_call", call_id="i1", name="exec_command",
                   arguments='{"cmd":"ls"}'),
            record("response_item", type="message", role="user",
                   content=[{"type": "input_text", "text": "<turn_aborted>\ninterrupted"}]),
            record("response_item", type="message", role="user",
                   content=[{"type": "input_text", "text": "# AGENTS.md instructions\nrules"}]),
            record("response_item", type="message", role="user",
                   content=[{"type": "input_text", "text": "<in-app-browser-context>url"}]),
            record("response_item", type="message", role="user",
                   content=[{"type": "input_text", "text": "<external_codex_apps_open_page>{}"}]),
            record("response_item", type="message", role="user",
                   content=[{"type": "input_text", "text": "<permissions instructions>p"}]),
            record("token_usage_record", usage={"input_tokens": 10, "output_tokens": 2}),
            record("response_item", type="message", role="user",
                   content=[{"type": "input_text", "text": "<send_user_message_question_reply>[]"}]),
        ]
        ip = self.write("inj", inj_rows)
        ir = codex.parse(str(ip), keep_ctx=True)
        self.assertEqual([b["k"] for b in ir["ctx"]],
                         ["tool_call", "injected", "injected", "injected", "injected", "injected", "user"])
        self.assertEqual(ir["calls"][0]["tool"], "exec_command")

    def test_reverse_stops_and_changed_file_discards_old_count(self):
        path = self.write("test", [message("needle")] * 20)
        index = T.STORE.sessions()
        q = dict(q=["needle"], sort=["latest"], scope=["blocks"], per=["2"])
        with patch.object(codex, "_response_type", wraps=codex._response_type) as head:
            result = retrieval.search(T, q, index)
        self.assertEqual([r["idx"] for r in result["data"]], [19, 18])
        self.assertEqual(head.call_count, 2)
        with path.open("ab") as stream:
            stream.write(json.dumps(message("needle new")).encode() + b"\n")
        with patch.object(T.G, "build", wraps=T.G.build) as full:
            result = retrieval.search(T, q, index)
        self.assertEqual(full.call_count, 1)
        self.assertEqual(result["data"][0]["idx"], 20)


class Streaming(unittest.TestCase):
    def test_keyword_split_across_chunks_and_json_escapes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.jsonl"
            raw = rollout([message("x" * 50 + "NeEdLe"), message("needle")])
            raw = raw.replace(b"needle", b"n\\u0065edle")
            path.write_bytes(raw)
            with patch.object(codex, "_FOLD_CHUNK", 7):
                self.assertTrue(codex._line_may_match(b"12345NEedle", [b"needle"], True, 5))
                status, rows = codex.search_blocks_early(
                    str(path), "needle", [b"needle"], True, 2, T._hit_positions)
            self.assertEqual(status, "full")
            self.assertEqual([(r[0], r[-1]) for r in rows], [(0, 50), (1, 0)])

    def test_no_call_id_defers_to_ordered_pairing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.jsonl"
            path.write_bytes(rollout([
                record("response_item", type="function_call", name="exec_command", arguments="{}"),
                record("response_item", type="function_call_output", output="unique-result"),
            ]))
            result = codex.search_blocks_early(
                str(path), "unique-result", [b"unique-result"], True, 1, T._hit_positions)
            self.assertEqual(result, ("fallback", None))

    def test_saturation_stops_collecting_and_never_excludes(self):
        bb = bloom.BloomBuilder()
        bb.add("a" * (1 << 20))
        self.assertFalse(bb._seen_b)
        bb.add("needle 之后的文本")
        self.assertFalse(bb._acc)
        self.assertTrue(bloom.may_contain(bb.finish(), bloom.query_checks("needle")))
        kept = bloom.BloomBuilder(keep_grams=True)
        kept.add("a" * (1 << 20))
        self.assertIsNotNone(kept.grams_u32())
        repeated = bloom.BloomBuilder()
        repeated.add("repeat " * 160000)
        self.assertNotEqual(repeated.finish(), b"\xff" * bloom.BLOOM_BYTES)

    def test_long_literal_and_interpolation(self):
        body = "s" * 40000
        self.assertEqual(codex_runs._js_literal('"' + body + r'\n\t\""', 0)[0], body + '\n\t"')
        self.assertIsNone(codex_runs._js_literal("`" + body + "${value}`", 0)[0])
        self.assertEqual(codex_runs._js_literal(r"`\${value}`", 0)[0], "${value}")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux libzstd SONAME")
    def test_zstd_long_line_crosses_chunks_and_frames(self):
        with patch.object(_zstd.ctypes.util, "find_library", side_effect=AssertionError):
            self.assertEqual(next(_zstd._candidates()), "libzstd.so.1")
        try:
            lib = ctypes.CDLL("libzstd.so.1")
        except OSError:
            self.skipTest("libzstd not available")
        _, lines = _zstd._bind(lib)
        lib.ZSTD_compress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                                      ctypes.c_size_t, ctypes.c_int]
        lib.ZSTD_compress.restype = ctypes.c_size_t

        def compress(raw):
            out = ctypes.create_string_buffer(len(raw) * 2 + 1024)
            size = lib.ZSTD_compress(out, len(out), raw, len(raw), 1)
            self.assertFalse(lib.ZSTD_isError(size))
            return out.raw[:size]

        with tempfile.TemporaryDirectory() as tmp, patch.object(_zstd, "_IN_CHUNK", 17):
            path = Path(tmp) / "test.jsonl.zst"
            large = b"a" * (_zstd._CHUNK * 4 + 17)
            path.write_bytes(compress(b"first\n" + large) + compress(b"tail\n\nend"))
            self.assertEqual(list(lines(path)), [b"first\n", large + b"tail\n", b"\n", b"end"])
            self.assertEqual(list(lines(path, strip_nl=True)), [b"first", large + b"tail", b"", b"end"])

    def test_compaction_marker_and_agent_message(self):
        rows = [
            record("response_item", type="message", role="user",
                   content=[{"type": "input_text", "text": "hello"}]),
            record("response_item", type="compaction", encrypted_content="enc"),
            record("token_usage_record", usage={"input_tokens": 20, "output_tokens": 5}),
            record("response_item", type="agent_message", author="/root/sub", recipient="/root",
                   content=[{"type": "input_text", "text": "AgentNeedle done"}]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.jsonl"
            path.write_bytes(rollout(rows))
            full = codex.parse(str(path), keep_ctx=True)
            fast = codex.parse(str(path), keep_ctx=False)
            self.assertEqual([b["k"] for b in full["ctx"]], ["user", "injected"])
            self.assertEqual(full["meta"]["_compactions"][0]["kind"], "compaction")
            self.assertTrue(full["meta"]["_compactions"][0]["marker_only"])
            self.assertFalse(full["calls"][0].get("reset_before"))
            self.assertEqual(fast["calls"][0]["ctxN"], full["calls"][0]["ctxN"])
            cands = list(codex.candidate_blocks(str(path), [b"agentneedle"], True))
            self.assertEqual(len(cands), 1)
            self.assertEqual((cands[0][0], cands[0][1]["k"]), (1, "injected"))

    def test_json_top_depth_one_matches_reference(self):
        import gen_trace as G

        def ref(buf, limit):
            depth, in_str, esc = 0, False, False
            for b in buf[:limit]:
                if in_str:
                    if esc:
                        esc = False
                    elif b == 92:
                        esc = True
                    elif b == 34:
                        in_str = False
                else:
                    if b == 34:
                        in_str = True
                    elif b == 123:
                        depth += 1
                    elif b == 125:
                        depth -= 1
            return (not in_str) and depth == 1

        cases = [
            b'{"a":1,"b":',
            b'{"a":"x\\"}","b":',
            b'{"a":"x\\\\","b":',
            b'{"a":"x\\',
            b'{"a":{"nested":1},"b":',
            b'{"a":"{unclosed","b":',
            b'{"a":"}","b":',
            b'{"a":"abc\\"def\\"ghi","b":',
            b'{"a":"\\\\\\"\\\\\\"","b":',
            b'{"a":"trailing\\"',
            b'"a"{"b":',
            b'{"a":"\x00',
            b'{}',
            b'{',
        ]
        for buf in cases:
            for limit in (len(buf), max(0, len(buf) - 1)):
                self.assertEqual(G._json_top_depth_one(buf, limit), ref(buf, limit), (buf, limit))

    @unittest.skipUnless(sys.platform.startswith("linux") and not os.environ.get("TRACE_FORCE_SPAWN"),
                         "Linux fork/forkserver threshold")
    def test_find_blocks_parallel_with_mixed_codex_target(self):
        from concurrent.futures import ProcessPoolExecutor
        from unittest.mock import MagicMock
        import trace_server as T

        big_cx = {"id": "codex-big", "ws": "w", "src": "codex", "path": "codex://big",
                  "file": "", "source_bytes": 18 * 1024 * 1024, "calls": 1}
        wb = {"id": "wb-small", "ws": "w", "src": "workbuddy", "path": "/tmp/nonexistent.jsonl",
              "file": "", "source_bytes": 1024, "calls": 1}
        pool = MagicMock()
        fut = MagicMock()
        fut.result.return_value = []
        pool.__enter__.return_value = pool
        pool.__exit__.return_value = False
        pool.submit.return_value = fut
        with patch.dict(os.environ, {"TRACE_NO_FIND_PARALLEL": "", "TRACE_NO_PREFILTER": "1"}, clear=False), \
                patch.object(T.STORE, "sessions", return_value=[big_cx, wb]), \
                patch.object(T.STORE, "_cache", {}), \
                patch.object(T.G, "_can_spawn_pool", return_value=True), \
                patch.object(ProcessPoolExecutor, "__new__", return_value=pool) as ctor:
            T.FIND_CACHE.clear()
            T.find_blocks("needle_mixed_par", refresh=True)
            self.assertTrue(ctor.called)

    def test_store_fresh_codex_fast_path(self):
        import trace_server as T

        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "part1.jsonl"
            p2 = Path(tmp) / "part2.jsonl"
            p1.write_text("a", encoding="utf-8")
            p2.write_text("bb", encoding="utf-8")
            st1, st2 = p1.stat(), p2.stat()
            sig1 = (st1.st_mtime_ns, st1.st_size)
            sig2 = (st2.st_mtime_ns, st2.st_size)
            entry = {"id": "codex-fp", "src": "codex", "file": str(p1),
                     "_rev": ("codex", str(p1), sig1, ((str(p1), sig1), (str(p2), sig2)), 1, 1, 10, 1)}
            with patch.object(T.STORE, "peek_by_id", return_value=entry), \
                    patch.object(T.STORE, "sessions") as rescan:
                T.STORE.fresh("codex-fp", light_ok=True)
                self.assertFalse(rescan.called)
                p2.write_text("bbb", encoding="utf-8")
                T.STORE.fresh("codex-fp", light_ok=True)
                self.assertEqual(rescan.call_count, 1)
                p2.unlink()
                T.STORE.fresh("codex-fp", light_ok=True)
                self.assertEqual(rescan.call_count, 2)

    def test_codex_compacted_fast_skip_preserves_marker_and_clears_pending(self):
        big_hist = [{"role": "user", "content": "x" * 2000} for _ in range(40)]
        rows = [
            record("response_item", type="message", role="user",
                   content=[{"type": "input_text", "text": "before"}]),
            {"timestamp": "2026-03-01T00:00:05.000Z", "type": "compacted",
             "payload": {"replacement_history": big_hist}},
            {"timestamp": 1772323210000, "type": "compacted",
             "payload": {"replacement_history": big_hist}},
            record("response_item", type="message", role="assistant",
                   content=[{"type": "output_text", "text": "after"}]),
            record("token_usage_record", usage={"input_tokens": 50, "output_tokens": 5}),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "compacted.jsonl"
            path.write_bytes(rollout(rows))
            with patch.object(codex, "strip_image_payloads", wraps=codex.strip_image_payloads) as strip:
                full = codex.parse(str(path), keep_ctx=True)
                # compacted 大行必须跳过 strip_image_payloads 与 json.loads
                self.assertEqual(strip.call_count, 4)
            comps = full["meta"]["_compactions"]
            self.assertEqual(len(comps), 2)
            self.assertEqual([c["at"] for c in comps], [1, 1])
            self.assertEqual([c["kind"] for c in comps], ["compacted", "compacted"])
            self.assertTrue(all(c["marker_only"] for c in comps))
            self.assertTrue(all(c["ts"] for c in comps))
            self.assertTrue(full["calls"][0].get("reset_before"))
            self.assertEqual(len(full["ctx"]), 2)

    def test_bloom_cjk_and_early_saturation(self):
        from core import bloom as bl

        sample = "性能分析与缓存优化 TokenTrace_2027 索引构建速度测试\n".encode("utf-8") * 5
        bf = bl.bloom_from_raw_bytes(sample)
        bf_g, grams = bl.bloom_from_raw_bytes(sample, keep_grams=True)
        self.assertEqual(bf, bf_g)
        self.assertIsNotNone(grams)
        for term in ("性能", "缓存优化", "tokentrace", "索引构建"):
            self.assertTrue(bl.may_contain(bf, bl.query_checks(term)), term)
        # 超过 2 MiB 的高熵 ASCII 块应在 _feed 阶段早停返回全 1 位图且不入倒排。
        big_ascii = b" ".join(b"a%06d" % i for i in range(120_000))
        self.assertEqual(bl.bloom_from_raw_bytes(big_ascii, keep_grams=False), b"\xff" * bl.BLOOM_BYTES)

    def test_search_scope_all_skips_codex_blocks_when_bloom_misses(self):
        from core import bloom as bl
        import trace_server as T

        bb = bl.BloomBuilder()
        bb.add("only_present_token")
        blm = bb.finish()
        fake = {"id": "codex-miss", "ws": "/tmp", "src": "codex", "path": "codex://miss",
                "file": "/tmp/fake.jsonl", "mtime": 1000, "bloom": blm, "bloom_scope": "blocks"}
        with patch.object(T.STORE, "sessions", return_value=[fake]), \
                patch.object(T.STORE, "_cache", {}), \
                patch.object(T, "_block_rows_ext", return_value=None), \
                patch.object(codex, "search_blocks_early", side_effect=AssertionError("should skip blocks")), \
                patch.object(codex, "reasoning_summaries_may_match", return_value=False) as rsm:
            T.SEARCH_CACHE.clear()
            hits = T.search("absent_needle_zzqxv", scope="all")
            self.assertEqual(hits[0], [])
            self.assertEqual(rsm.call_count, 1)

    def test_store_byte_budget_lru_evicts_heavy_sessions(self):
        import trace_server as T

        st = T.Store(cap=10)
        st.budget_bytes = 2 * 1024 * 1024
        with st.lock:
            def make_d(sid, chars):
                return {"s": {"id": sid, "path": "/tmp/" + sid, "_rev": (1,)},
                        "ctx": [{"t": "x" * chars}], "calls": []}
            st._cache_set_locked("a", make_d("a", 600_000))
            st._cache_set_locked("b", make_d("b", 600_000))
            self.assertEqual(list(st._cache.keys()), ["b"])
            self.assertLessEqual(st._cache_bytes, st.budget_bytes)
            st._cache_set_locked("huge", make_d("huge", 2_000_000))
            # 超预算单条仍保留自身，避免当前查看的巨型会话立刻自淘汰
            self.assertEqual(list(st._cache.keys()), ["huge"])
            st._cache_drop_locked("huge")
            self.assertEqual(st._cache_bytes, 0)

    def test_codex_tail_append_checkpoint_parity_and_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "live.jsonl"
            base_rows = [
                record("response_item", type="message", role="user",
                       content=[{"type": "input_text", "text": "start"}]),
                record("response_item", type="function_call", name="shell", call_id="c1",
                       arguments='{"cmd":"ls"}'),
                record("token_usage_record", usage={"input_tokens": 100, "output_tokens": 10}),
            ]
            p.write_bytes(rollout(base_rows))
            with patch.object(codex, "_TAIL_CKPT_MIN_BYTES", 0):
                codex._TAIL_CKPT.pop(str(p), None)
                codex._PARSED.pop(str(p), None)
                try:
                    # 1. 初次建点
                    r1 = codex.parse_one(str(p))[1]
                    self.assertEqual(r1, codex.parse(str(p), keep_ctx=False))
                    self.assertIn(str(p), codex._TAIL_CKPT)
                    off1 = codex._TAIL_CKPT[str(p)][1]

                    # 2. 追加含未终止残行的尾部，再补完该行 + compacted + 新调用
                    extra1 = json.dumps({"timestamp": "2026-03-01T00:00:05.000Z",
                                         "type": "compacted", "payload": {"replacement_history": []}}) + "\n"
                    partial = '{"timestamp":"2026-03-01T00:00:06.000Z","type":"token_usage_record","payload":{"usage":{"input_tokens":200,"output_tokens":20}}}'
                    with p.open("ab") as fh:
                        fh.write((extra1 + partial).encode("utf-8"))
                    r2 = codex._parse_cached(str(p))
                    self.assertEqual(r2, codex.parse(str(p), keep_ctx=False))
                    # 残行未带换行，检查点不能越过残行起点
                    self.assertGreater(codex._TAIL_CKPT[str(p)][1], off1)
                    self.assertLess(codex._TAIL_CKPT[str(p)][1], p.stat().st_size)

                    # 3. 补全换行并再追加一条调用（验证不重复、不漏记）
                    with p.open("ab") as fh:
                        fh.write(b"\n" + (json.dumps(record(
                            "token_usage_record", usage={"input_tokens": 300, "output_tokens": 30})) + "\n").encode())
                    r3 = codex.parse_one(str(p))[1]
                    self.assertEqual(r3, codex.parse(str(p), keep_ctx=False))
                    self.assertEqual([c["pin"] for c in r3["calls"]], [100, 200, 300])
                    self.assertTrue(r3["calls"][1].get("reset_before"))

                    # 4. 截断/重写（更大体积但头部变化）必须回退全量解析
                    rewritten = rollout([
                        record("response_item", type="message", role="user",
                               content=[{"type": "input_text", "text": "rewritten " * 120}]),
                        record("token_usage_record", usage={"input_tokens": 77, "output_tokens": 7}),
                    ], sid="new-sid")
                    p.write_bytes(rewritten)
                    r4 = codex.parse_one(str(p))[1]
                    self.assertEqual(r4, codex.parse(str(p), keep_ctx=False))
                    self.assertEqual(r4["sid"], "new-sid")
                    self.assertEqual([c["pin"] for c in r4["calls"]], [77])

                    # 5. 截断到更短尺寸
                    short = rollout([record("token_usage_record", usage={"input_tokens": 11, "output_tokens": 1})],
                                    sid="short-sid")
                    p.write_bytes(short)
                    r5 = codex.parse_one(str(p))[1]
                    self.assertEqual(r5, codex.parse(str(p), keep_ctx=False))
                    self.assertEqual([c["pin"] for c in r5["calls"]], [11])
                finally:
                    codex._TAIL_CKPT.pop(str(p), None)
                    codex._PARSED.pop(str(p), None)

    def test_codex_tail_ckpt_size_priority_and_mru_reserve(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            try:
                with patch.object(codex, "_TAIL_CKPT_MIN_BYTES", 0), \
                        patch.object(codex, "_TAIL_CKPT_MAX", 6), \
                        patch.object(codex, "_TAIL_CKPT_MRU_KEEP", 2):
                    codex._TAIL_CKPT.clear()
                    big = Path(tmp) / "big.jsonl"
                    big.write_bytes(rollout([
                        record("response_item", type="message", role="user",
                               content=[{"type": "input_text", "text": "x" * 16000}]),
                        record("token_usage_record", usage={"input_tokens": 10, "output_tokens": 1}),
                    ], sid="big-sid"))
                    paths.append(str(big))
                    codex.parse_one(str(big))
                    for i in range(12):
                        sp = Path(tmp) / ("small-%02d.jsonl" % i)
                        sp.write_bytes(rollout([
                            record("token_usage_record", usage={"input_tokens": i + 1, "output_tokens": 1}),
                        ], sid="s-%02d" % i))
                        paths.append(str(sp))
                        codex.parse_one(str(sp))
                    self.assertEqual(len(codex._TAIL_CKPT), 6)
                    self.assertIn(str(big), codex._TAIL_CKPT)
                    self.assertIn(str(Path(tmp) / "small-10.jsonl"), codex._TAIL_CKPT)
                    self.assertIn(str(Path(tmp) / "small-11.jsonl"), codex._TAIL_CKPT)
            finally:
                for p in paths:
                    codex._TAIL_CKPT.pop(p, None)
                    codex._PARSED.pop(p, None)

    def test_store_fresh_codex_single_session_incremental_refresh(self):
        import gen_trace as G
        import trace_server as T
        from sources import bridge

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rollout-inc.jsonl"
            p.write_bytes(rollout([
                record("response_item", type="message", role="user",
                       content=[{"type": "input_text", "text": "hello"}]),
                record("token_usage_record", usage={"input_tokens": 100, "output_tokens": 10}),
            ], sid="inc"))
            st = p.stat()
            fsig = (st.st_mtime_ns, st.st_size)
            store = T.Store()
            with patch.object(codex, "_TAIL_CKPT_MIN_BYTES", 0):
                try:
                    r0 = codex._parse_cached(str(p))
                    summ0 = bridge.merge_files("codex", [(str(p), r0)], mtime_map={str(p): fsig[0] / 1e9})[0]
                    summ0["_ver"] = ((str(p), fsig),)
                    rev0 = G._ext_rev(summ0, {"codex": {str(p): fsig}})
                    summ0["_rev"] = rev0
                    other = dict(summ0, id="codex-other", path="other", file="other",
                                 _rev=("codex", "other", fsig, (("other", fsig),), 1, 1, 10, 1))
                    idx0 = G.SessionIndex([summ0, other], {}, False,
                                          {"codex-inc": rev0, "codex-other": other["_rev"]})
                    store._index = idx0
                    store._by_id = {x["id"]: x for x in idx0}
                    store._deep = True
                    store._digests["codex-inc"] = {"cost": 1}
                    store._cache["codex-other"] = {"s": other}
                    store._cache_est["codex-other"] = 100
                    store._cache_bytes = 100
                    G._EXT_CODEX_FILES[str(p)] = (fsig, r0)

                    # 追加一行后走单会话增量快路径，不触发 G.scan_all()
                    with p.open("ab") as fh:
                        fh.write((json.dumps(record(
                            "token_usage_record", usage={"input_tokens": 250, "output_tokens": 25})) + "\n").encode())
                    with patch.object(G, "scan_all", side_effect=AssertionError("should not full rescan")):
                        store.fresh("codex-inc", light_ok=True)
                    updated = store.peek_by_id("codex-inc")
                    self.assertEqual(updated["calls"], 2)
                    self.assertNotEqual(updated["_rev"], rev0)
                    self.assertTrue(store._deep)
                    self.assertNotIn("codex-inc", store._digests)
                    self.assertIn("codex-other", store._cache)

                    # 子会话不能走父组局部替换，必须回退 sessions()
                    raw_updated = store._index.stats[0]
                    sub = dict(raw_updated, id="codex-sub", is_sub=1)
                    store._index = G.SessionIndex([raw_updated, sub], {}, False,
                                                  {"codex-inc": updated["_rev"], "codex-sub": updated["_rev"]})
                    store._by_id = {x["id"]: x for x in store._index}
                    with p.open("ab") as fh:
                        fh.write((json.dumps(record(
                            "token_usage_record", usage={"input_tokens": 300, "output_tokens": 30})) + "\n").encode())
                    with patch.object(store, "sessions") as rescan:
                        store.fresh("codex-sub", light_ok=True)
                        self.assertEqual(rescan.call_count, 1)
                    # 文件删除必须回退 sessions()
                    p.unlink()
                    with patch.object(store, "sessions") as rescan:
                        store.fresh("codex-inc", light_ok=True)
                        self.assertEqual(rescan.call_count, 1)
                finally:
                    codex._TAIL_CKPT.pop(str(p), None)
                    codex._PARSED.pop(str(p), None)
                    G._EXT_CODEX_FILES.pop(str(p), None)
                    G._EXT_CODEX_MERGED.pop("inc", None)

    def test_codex_parts_cache_holds_over_128_shards(self):
        import trace_server as T
        from server import codex_parts

        store = T.Store()
        s = {"id": "codex-many", "src": "codex", "ws": "w", "root": "many"}
        fake_r = {"meta": {"_turn_events": (), "_compactions": ()}, "bad": 0}
        with patch.object(codex_parts.codex if hasattr(codex_parts, "codex") else codex, "parse", return_value=fake_r), \
                patch.object(codex_parts, "_verify", return_value=True):
            for i in range(200):
                codex_parts._index(store, s, ("p%d.jsonl" % i, i, 1))
        self.assertEqual(len(store._wait_parts), 200)
        self.assertIn(("codex-many", codex_parts.session_workspace_key(s), "many", ("p0.jsonl", 0, 1)),
                      store._wait_parts)

    def test_codex_runs_guards_keep_security_and_skip_plain_json(self):
        from server import codex_runs

        with patch.object(codex_runs, "_json", wraps=codex_runs._json) as spy:
            out = codex_runs.unwrap_script(
                "Script completed\nWall time 0.1 seconds\nOutput:\n"
                + '{"a":1,"b":2}')
            self.assertEqual(out["state"], "completed")
            self.assertEqual(spy.call_count, 0)
            arr_out = codex_runs.unwrap_script('[{"a":1},{"b":2}]')
            self.assertEqual(arr_out["state"], "other")
            self.assertEqual(spy.call_count, 0)
            # 含 \u 转义的 chunk_id 仍必须走严格 _unique 解析（重复键被拒绝）
            dup = codex_runs.unwrap_script(
                '[{"type":"input_text","text":"Script completed\\nWall time 0.1 seconds\\nOutput:\\n"},'
                '{"type":"input_text","text":"{\\"\\u0063hunk_id\\":\\"a\\",\\"chunk_id\\":\\"b\\",\\"wall_time_seconds\\":0.1,\\"output\\":\\"ok\\",\\"exit_code\\":0}"}]')
            self.assertIsNone(dup["exit_code"])
            self.assertGreaterEqual(spy.call_count, 1)

    def test_guardian_skips_store_get_in_rank_and_tools(self):
        import gen_trace as G
        import trace_server as T

        g_rows_c = G.session_rows(
            [],
            [{"seq": 1, "ts": 1760000000000, "model": "gpt-5", "tool": "最终回答",
              "pin": 500, "hit": 200, "pout": 40, "credit": 0, "turn": 1, "ctxN": 0, "vf": 0}],
        )[1]
        guardian = {
            "id": "codex-guardian-test", "title": "g", "ws": "/w", "src": "codex",
            "agent": "codex-guardian", "is_sub": 1, "root": "r1",
            "rows_c": g_rows_c, "_rev": ("codex", 1),
        }
        normal_rb, normal_rc, normal_uses = G.session_rows(
            [{"k": "user", "l": "你的输入", "n": 12, "e": 4, "ts": 1760000000000, "c": ""}],
            [{"seq": 1, "ts": 1760000000000, "model": "gpt-5", "tool": "Bash",
              "pin": 1000, "hit": 500, "pout": 50, "credit": 0, "turn": 1, "ctxN": 1, "vf": 0}],
        )
        normal = {
            "id": "wb-normal-test", "title": "n", "ws": "/w", "src": "workbuddy",
            "rows_b": normal_rb, "rows_c": normal_rc, "uses": normal_uses, "_rev": (1, 1),
        }
        idx = [normal, guardian]
        with patch.object(T.STORE, "sessions", return_value=idx), \
                patch.object(T.STORE, "get", side_effect=AssertionError("should not STORE.get guardian")):
            T._RANK_CACHE.clear()
            T.TOOL_CACHE.clear()
            self.assertEqual(len(T.rank_rows("block")), 1)
            self.assertEqual(len(T.rank_rows("call")), 2)
            _shown_b, tot_b, _, _ = T._rank_topk_scan(idx, "block", "est", "desc", (), "", "", False, "", 0, 10)
            self.assertEqual(tot_b, 1)
            _shown_c, tot_c, _, _ = T._rank_topk_scan(idx, "call", "tot", "desc", (), "", "", False, "", 0, 10)
            self.assertEqual(tot_c, 2)
            ts = T.tool_stats(base=idx)
            self.assertEqual(ts["total_calls"], 2)

    def test_find_and_search_cache_survive_ttl_when_fingerprint_unchanged(self):
        import gen_trace as G
        import trace_server as T

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "wb-ttl.jsonl"
            p.write_text(json.dumps({
                "type": "message", "role": "user", "timestamp": 1760000000000,
                "content": [{"type": "text", "text": "unique_ttl_needle_alpha"}],
            }) + "\n", encoding="utf-8")
            st = p.stat()
            s = {"id": "wb-ttl", "ws": "/w", "src": "workbuddy", "path": str(p),
                 "mtime": st.st_mtime, "_rev": (st.st_mtime_ns, st.st_size)}
            idx = [s]
            T.FIND_CACHE.clear()
            T.SEARCH_CACHE.clear()
            with patch.object(T.STORE, "sessions", return_value=idx):
                r1 = T.find_blocks("unique_ttl_needle_alpha")
                self.assertEqual(len(r1[0]), 1)
                for ent in T.FIND_CACHE.values():
                    ent["ts"] -= T.FIND_CACHE_TTL + 30
                with patch.object(T, "_block_rows_for", side_effect=AssertionError("should reuse FIND_CACHE")), \
                        patch.object(T, "_block_rows_line", side_effect=AssertionError("should reuse FIND_CACHE")):
                    r2 = T.find_blocks("unique_ttl_needle_alpha")
                self.assertEqual(len(r2[0]), 1)

                s1 = T.search("unique_ttl_needle_alpha")
                self.assertEqual(len(s1[0]), 1)
                for k, v in list(T.SEARCH_CACHE.items()):
                    T.SEARCH_CACHE[k] = (v[0], v[1] - T.FIND_CACHE_TTL - 30) + v[2:]
                with patch.object(T, "_search_session", side_effect=AssertionError("should reuse SEARCH_CACHE")):
                    s2 = T.search("unique_ttl_needle_alpha")
                self.assertEqual(len(s2[0]), 1)

    def test_handoff_report_cache_and_isolation(self):
        import trace_server as T
        from server import handoff

        d = {
            "s": {"id": "wb-h1", "src": "workbuddy", "ws": "/w", "_rev": (123, 456)},
            "ctx": [
                {"k": "user", "l": "你的输入", "n": 10, "t": "修复缓存问题", "ts": 1760000000000},
                {"k": "assistant", "l": "助手的回答", "n": 12, "t": "已完成修复并验证", "ts": 1760000005000},
            ],
            "calls": [], "turns": [], "meta": {},
        }
        with patch.object(handoff, "_observations", wraps=handoff._observations) as spy:
            r1 = handoff.report(T, d, {"context_chars": ["400"]})
            r1["data"]["completed"].append({"kind": "mutated"})
            r2 = handoff.report(T, d, {"context_chars": ["400"]})
            self.assertEqual(spy.call_count, 1)
            self.assertNotIn({"kind": "mutated"}, r2["data"]["completed"])

    def test_workbuddy_rows_lean_fast_strip_parity(self):
        import gen_trace as G
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "wb-strip.jsonl"
            big_reas = "思考内容 " + ("x" * 2048)
            big_tr = {"rawResponse": {"stdout": "Z" * 2048, "exitCode": 0}}
            rows = [
                {"id": "1", "timestamp": 1760000000000, "type": "session-meta", "meta": {}},
                {"id": "2", "timestamp": 1760000001000, "type": "reasoning",
                 "providerData": {"agent": "cli", "model": "m1"},
                 "content": [], "rawContent": "R" * 2048},
                {"id": "3", "timestamp": 1760000002000, "type": "function_call",
                 "providerData": {"agent": "cli", "reasoning": big_reas,
                                  "rawUsage": {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 600,
                                               "completion_tokens": 80}},
                 "callId": "c1", "name": "Bash", "arguments": '{"command":"echo ok"}'},
                {"id": "4", "timestamp": 1760000003000, "type": "function_call_result",
                 "name": "Bash", "callId": "c1", "status": "completed",
                 "output": {"text": "ok\n"},
                 "providerData": {"agent": "cli", "toolResult": big_tr},
                 "_meta": {"trace": "t" * 512}},
            ]
            p.write_text("\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in rows) + "\n",
                         encoding="utf-8")
            ref_rows = list(G._rows(str(p)))
            c0, ca0, m0, t0 = G.build(str(p), full=True, lean=True, scan=True, rows=ref_rows)
            c1, ca1, m1, t1 = G.build(str(p), full=True, lean=True, scan=True)
            self.assertEqual((c0, ca0, m0["_scan"], t0), (c1, ca1, m1["_scan"], t1))

    def test_zcode_and_opencode_incremental_scan_parity(self):
        import sqlite3
        from sources import opencode, zcode

        with tempfile.TemporaryDirectory() as tmp:
            zdb = Path(tmp) / "zcode.db"
            con = sqlite3.connect(str(zdb))
            con.row_factory = sqlite3.Row
            con.executescript("""
                CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, title TEXT, time_created INTEGER, time_deleted INTEGER);
                CREATE TABLE model_usage (session_id TEXT, started_at INTEGER, attempt_index INTEGER, model_id TEXT, input_tokens INTEGER, output_tokens INTEGER, cache_read_input_tokens INTEGER, turn_id INTEGER);
                CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, time_updated INTEGER, data TEXT);
                INSERT INTO session VALUES ('s1', NULL, '/w', 't1', 1760000000000, NULL);
                INSERT INTO session VALUES ('s2', NULL, '/w', 't2', 1760000001000, NULL);
                INSERT INTO model_usage VALUES ('s1', 1760000000100, 0, 'gpt-5', 100, 20, 50, 1);
                INSERT INTO model_usage VALUES ('s2', 1760000001100, 0, 'gpt-5', 200, 30, 100, 1);
            """)
            r1 = zcode.scan(con)
            self.assertEqual([x["pin"] for x in r1], [100, 200])
            con.execute("INSERT INTO model_usage VALUES ('s1', 1760000002000, 0, 'gpt-5', 50, 5, 10, 2)")
            con.commit()
            r2 = zcode.scan(con)
            self.assertEqual([x["pin"] for x in r2], [150, 200])
            con.close()

            odb = Path(tmp) / "opencode.db"
            con2 = sqlite3.connect(str(odb))
            con2.row_factory = sqlite3.Row
            con2.executescript("""
                CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT);
                CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT, title TEXT, agent TEXT, model TEXT, time_created INTEGER, time_updated INTEGER);
                CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, seq INTEGER, type TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
                CREATE TABLE session_part (id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, seq INTEGER, time_updated INTEGER, data TEXT);
                INSERT INTO session_v2 VALUES ('o1', NULL, NULL, '/w', 'ot1', 'opencode', 'gpt-5', 1760000000000, 1760000000000);
                INSERT INTO session_v2 VALUES ('o2', NULL, NULL, '/w', 'ot2', 'opencode', 'gpt-5', 1760000001000, 1760000001000);
            """)
            con2.execute("INSERT INTO session_message VALUES ('u1','o1',1,'user',1760000000100,1760000000100,?)",
                         (json.dumps({"text": "big user " * 200}),))
            con2.execute("INSERT INTO session_message VALUES ('a1','o1',2,'assistant',1760000000200,1760000000200,?)",
                         (json.dumps({"model": "gpt-5", "tokens": {"input": 300, "output": 40, "cache": {"read": 100}}}),))
            con2.commit()
            o1 = opencode.scan(con2)
            self.assertEqual([x["pin"] for x in o1], [400, 0])
            con2.execute("INSERT INTO session_message VALUES ('a2','o2',1,'assistant',1760000002200,1760000002200,?)",
                         (json.dumps({"model": "gpt-5", "tokens": {"input": 500, "output": 50, "cache": {"read": 0}}}),))
            con2.commit()
            o2 = opencode.scan(con2)
            self.assertEqual([x["pin"] for x in o2], [400, 500])
            con2.close()


if __name__ == "__main__":
    unittest.main()
