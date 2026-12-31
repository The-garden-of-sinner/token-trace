"""Antigravity 工具结果配对与块号一致性测试。使用独立临时目录和 HOME，不读真实会话。"""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory(prefix="tt-agy-results-home-")
os.environ["HOME"] = _TMP.name
os.environ["AG_HOME"] = str(Path(_TMP.name) / "ag")

from server import history
from sources import antigravity as A


def tearDownModule():
    _TMP.cleanup()


def _pvarint(n):
    out = bytearray()
    while True:
        b = n & 0x7f
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pbytes(field, data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return _pvarint((field << 3) | 2) + _pvarint(len(data)) + data


class AntigravityResults(unittest.TestCase):
    def _make_home(self):
        home = Path(tempfile.mkdtemp(dir=_TMP.name))
        (home / "conversations").mkdir(parents=True)
        return home

    @staticmethod
    def _tool_pl(name, args):
        inner = _pbytes(2, name) + _pbytes(3, args)
        return _pbytes(5, _pbytes(4, inner))

    def _build(self, sid, home, tool_rows, transcript_rows):
        dbdir = home / "conversations"
        trdir = home / "brain" / sid / ".system_generated" / "logs"
        trdir.mkdir(parents=True, exist_ok=True)
        dbp = dbdir / (sid + ".db")
        user_pl = _pbytes(19, _pbytes(2, "审阅一下代码"))
        con = sqlite3.connect(str(dbp))
        con.execute("create table steps (idx integer primary key, step_type integer, metadata blob, step_payload blob)")
        con.execute("create table gen_metadata (idx integer primary key, data blob)")
        con.execute("create table trajectory_metadata_blob (id text, data blob)")
        rows = ([(1, 14, b"", user_pl)]
                + [(i, 132, b"", self._tool_pl(n, a)) for i, n, a in tool_rows]
                + [(5, 15, b"", _pbytes(20, _pbytes(1, "最终中文答复") + _pbytes(3, "thinking summary")))])
        con.executemany("insert into steps values (?,?,?,?)", rows)
        con.commit()
        con.close()
        (trdir / "transcript_full.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in transcript_rows), encoding="utf-8")
        return dbp

    def test_pairing_running_and_block_alignment(self):
        sid = "11112222-3333-4444-5555-666677778888"
        home = self._make_home()
        dbp = self._build(
            sid, home,
            [(2, "run_command", json.dumps({"CommandLine": "pytest tests/test_x.py"})),
             (3, "read_file", json.dumps({"Path": "foo.py"})),
             (4, "read_file", json.dumps({"Path": "bar.py"}))],
            [{"type": "GENERIC", "step_index": 2, "status": "DONE",
              "content": "Created At: 2026-12-26T10:00:00+08:00\nCompleted At: 2026-12-26T10:00:01+08:00\n5 passed in 0.1s\n"},
             {"type": "GENERIC", "step_index": 3, "status": "RUNNING", "content": "still running partial"},
             {"type": "GENERIC", "step_index": 4, "status": "DONE", "content": "SpecialNeedle123 here\n"}])
        parsed = A.parse(str(dbp), keep_ctx=True, home=str(home))
        ctx = parsed["ctx"]
        tcs = [(i, b) for i, b in enumerate(ctx) if b["k"] == "tool_call"]
        self.assertEqual(len(tcs), 3)
        i2, b2 = tcs[0]
        self.assertEqual(b2["result_idx"], i2 + 1)
        self.assertEqual(ctx[i2 + 1]["k"], "tool_result")
        self.assertIn("5 passed", ctx[i2 + 1]["t"])
        self.assertNotIn("Created At:", ctx[i2 + 1]["t"])
        # RUNNING 中间快照不配对最终结果
        i3, b3 = tcs[1]
        self.assertIsNone(b3.get("result_idx"))
        self.assertTrue(b3.get("running_result"))
        s = {"id": "antigravity-" + sid, "src": "antigravity"}
        ev = {a["idx"]: a for a, _ in history.action_evidence(s, ctx)}
        self.assertEqual((ev[i2]["operation"], ev[i2]["command"], ev[i2]["status"]),
                         ("shell", "pytest tests/test_x.py", "ok"))
        self.assertTrue(ev[i3]["running_result"])

        def hit_fn(text, term, cap):
            pos = text.find(term)
            return ([pos] if pos >= 0 else []), 1
        st, rows_e = A.search_blocks_early(str(dbp), "SpecialNeedle123", 10, hit_fn)
        self.assertIn(st, ("complete", "done", "full"))
        self.assertTrue(rows_e)
        for cur_idx, kind, label, chars, txt, mpos in rows_e:
            self.assertEqual(ctx[cur_idx]["k"], kind)
            self.assertIn("SpecialNeedle123", ctx[cur_idx]["t"])
        # 全局块号与解析 ctx 下标对齐：每个返回的 idx 都能在 ctx 里定位到同类型块
        st_all, rows_all = A.search_blocks_early(str(dbp), "a", 100, hit_fn)
        for cur_idx, kind, *_ in rows_all or []:
            self.assertEqual(ctx[cur_idx]["k"], kind)
        # step_type=15 优先读取用户可见答复 f20.f1，不被英文思考摘要 f20.f3 覆盖。
        self.assertEqual([b["t"] for b in ctx if b["k"] == "assistant"], ["最终中文答复"])
        st_rep, rows_rep = A.search_blocks_early(str(dbp), "最终中文答复", 5, hit_fn)
        self.assertIn(st_rep, ("complete", "done", "full"))
        self.assertEqual(rows_rep[0][0], next(i for i, b in enumerate(ctx) if b["k"] == "assistant"))

    def test_missing_transcript_keeps_calls_unpaired(self):
        sid = "99990000-1111-2222-3333-444455556666"
        home = self._make_home()
        dbp = self._build(
            sid, home,
            [(2, "read_file", json.dumps({"Path": "a.py"}))],
            [])
        # 删除 transcript，模拟只有数据库没有外部日志的场景
        (home / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl").unlink()
        parsed = A.parse(str(dbp), keep_ctx=True, home=str(home))
        self.assertTrue(all(b["k"] != "tool_result" for b in parsed["ctx"]))

    def test_transcript_complete_skips_gen_record_decoding(self):
        from unittest import mock
        sid = "aaaa1111-2222-3333-4444-555566667777"
        home = self._make_home()
        dbp = self._build(
            sid, home,
            [(2, "read_file", json.dumps({"Path": "a.py"}))],
            [{"type": "PLANNER_RESPONSE", "step_index": 2,
              "created_at": "2026-12-26T10:00:00+08:00",
              "input_tokens": 100, "cache_read_tokens": 40, "output_tokens": 20,
              "model": "gemini-2.5-pro", "tool_calls": [{"name": "read_file"}]}])
        con = sqlite3.connect(str(dbp))
        con.execute("insert into gen_metadata values (0, ?)", (b"unused-blob",))
        con.commit()
        con.close()
        with mock.patch.object(A, "_gen_record", side_effect=AssertionError("should not decode")):
            parsed = A.parse(str(dbp), keep_ctx=False, home=str(home))
        self.assertEqual(len(parsed["calls"]), 1)
        self.assertEqual(parsed["calls"][0]["model"], "gemini-2.5-pro")
        self.assertEqual(parsed["calls"][0]["pin"], 140)
        self.assertEqual(parsed["calls"][0]["hit"], 40)
        # 若 transcript 缺模型名，仍应回退解析 gen_metadata
        trp = home / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl"
        trp.write_text(json.dumps({
            "type": "PLANNER_RESPONSE", "step_index": 2,
            "created_at": "2026-12-26T10:00:00+08:00",
            "input_tokens": 100, "cache_read_tokens": 40, "output_tokens": 20,
            "model": "", "tool_calls": [{"name": "read_file"}]}), encoding="utf-8")
        with mock.patch.object(A, "_gen_record", return_value={"pin": 140, "hit": 40, "pout": 20, "model": "fallback-m"}) as m_gen:
            parsed2 = A.parse(str(dbp), keep_ctx=False, home=str(home))
        self.assertTrue(m_gen.called)
        self.assertEqual(parsed2["calls"][0]["model"], "fallback-m")

    def test_partial_missing_tool_queries_only_missing_s15_rows(self):
        from unittest import mock
        sid = "bbbb1111-2222-3333-4444-555566667777"
        home = self._make_home()
        dbp = self._build(
            sid, home,
            [(2, "read_file", json.dumps({"Path": "a.py"}))],
            [{"type": "PLANNER_RESPONSE", "step_index": 2,
              "created_at": "2026-12-26T10:00:00+08:00",
              "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10,
              "model": "gemini-2.5-pro", "tool_calls": [{"name": "read_file"}]},
             {"type": "PLANNER_RESPONSE", "step_index": 5,
              "created_at": "2026-12-26T10:00:05+08:00",
              "input_tokens": 120, "cache_read_tokens": 0, "output_tokens": 10,
              "model": "gemini-2.5-pro"}])
        con = sqlite3.connect(str(dbp))
        con.execute("insert into gen_metadata values (0, ?)", (b"u0",))
        con.execute("insert into gen_metadata values (1, ?)", (b"u1",))
        con.execute("insert into steps values (6, 15, ?, ?)",
                    (b"", _pbytes(20, _pbytes(1, "skip me"))))
        con.commit()
        con.close()
        real_step = A._step15_tools
        decoded_n = 0

        def spy_step(pl):
            nonlocal decoded_n
            decoded_n += 1
            return real_step(pl)

        real_s15 = A._s15_tools
        seen_idxs = []

        def spy(c, idxs=None):
            seen_idxs.append(idxs)
            return real_s15(c, idxs=idxs)

        with mock.patch.object(A, "_s15_tools", side_effect=spy), \
                mock.patch.object(A, "_step15_tools", side_effect=spy_step):
            parsed = A.parse(str(dbp), keep_ctx=False, home=str(home))
        self.assertEqual(seen_idxs, [[5]])
        self.assertEqual(decoded_n, 1)
        self.assertEqual(parsed["calls"][0]["tool"], "read_file")
        self.assertEqual(parsed["calls"][1]["tool"], "")

    def test_error_invalid_and_canceled_results_pair_as_failed(self):
        sid = "cccc1111-2222-3333-4444-555566667777"
        home = self._make_home()
        dbp = self._build(
            sid, home,
            [(2, "mcp_fast_outline", json.dumps({"paths": ["a.py"]})),
             (3, "mcp_fast_checks", json.dumps({"commands": []})),
             (4, "mcp_fast_search", json.dumps({"queries": []}))],
            [{"type": "GENERIC", "step_index": 2, "status": "INVALID",
              "content": "Created At: 2026-12-29T14:42:50+08:00\nCompleted At: 2026-12-29T14:42:52+08:00\nmissing property 'toolSummary'\n"},
             {"type": "GENERIC", "step_index": 3, "status": "ERROR",
              "content": "Created At: 2026-12-29T14:43:00+08:00\nCompleted At: 2026-12-29T14:43:00+08:00\nconnection closed\n"},
             {"type": "GENERIC", "step_index": 4, "status": "CANCELED",
              "content": "user canceled tool call\n"}])
        parsed = A.parse(str(dbp), keep_ctx=True, home=str(home))
        ctx = parsed["ctx"]
        s = {"id": "antigravity-" + sid, "src": "antigravity"}
        acts = list(history.actions(s, ctx))
        self.assertEqual(
            [(a["status"], a["status_basis"], a.get("tool_status")) for a in acts],
            [("failed", "tool_status", "invalid"),
             ("failed", "tool_status", "error"),
             ("failed", "tool_status", "canceled")])
        self.assertIn("connection closed", ctx[acts[1]["result_idx"]]["t"])
        self.assertNotIn("Created At:", ctx[acts[0]["result_idx"]]["t"])

        def hit_fn(text, term, cap):
            pos = text.find(term)
            return ([pos] if pos >= 0 else []), 1

        st, rows = A.search_blocks_early(str(dbp), "connection closed", 5, hit_fn)
        self.assertIn(st, ("complete", "done", "full"))
        self.assertEqual(rows[0][0], acts[1]["result_idx"])

    def test_generic_exit_code_and_preserves_id_link_basis(self):
        from unittest import mock
        import gen_trace
        sid = "dddd1111-2222-3333-4444-555566667777"
        home = self._make_home()
        dbp = self._build(
            sid, home,
            [(2, "run_command", json.dumps({"CommandLine": "false"})),
             (3, "run_command", json.dumps({"CommandLine": "true"}))],
            [{"type": "GENERIC", "step_index": 2, "status": "DONE", "exit_code": 2,
              "content": "Created At: 2026-12-29T14:43:00+08:00\nCompleted At: 2026-12-29T14:43:01+08:00\nCommand exited with code 2.\n\nCommand output:\nbash error\n"},
             {"type": "GENERIC", "step_index": 3, "status": "DONE", "exit_code": 0,
              "content": "Command exited with code 0.\n\nCommand output:\nok\n"}])
        self.assertEqual(history._shell_exit("Command exited with code 1.\n\nCommand output:\nx", False), 1)
        with mock.patch.object(A, "AG_HOME", str(home)):
            ctx, _, _, _ = gen_trace.build("antigravity://" + sid, full=True)
        acts = list(history.actions({"id": "antigravity-" + sid, "src": "antigravity"}, ctx))
        self.assertEqual(
            [(a["status"], a["status_basis"], a["exit_code"], a["link_basis"]) for a in acts],
            [("failed", "exit_code", 2, "id"),
             ("ok", "exit_code", 0, "id")])
        self.assertEqual(ctx[acts[0]["result_idx"]]["request_idx"], acts[0]["idx"])
        self.assertEqual(ctx[acts[1]["result_idx"]]["request_idx"], acts[1]["idx"])
        self.assertTrue(dbp.exists())

    def test_db_status_resolves_stale_running_and_missing_terminal(self):
        sid = "eeee1111-2222-3333-4444-555566667777"
        home = self._make_home()
        dbp = home / "conversations" / (sid + ".db")
        trdir = home / "brain" / sid / ".system_generated" / "logs"
        trdir.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(dbp))
        con.execute("create table steps (idx integer primary key, step_type integer, "
                    "status integer, error_details blob, metadata blob, step_payload blob)")
        con.execute("create table gen_metadata (idx integer primary key, data blob)")
        con.execute("create table trajectory_metadata_blob (id text, data blob)")
        con.executemany(
            "insert into steps values (?,?,?,?,?,?)",
            [(1, 14, 3, b"", b"", _pbytes(19, _pbytes(2, "run tools"))),
             (2, 132, 3, b"", b"", self._tool_pl("run_command", json.dumps({"CommandLine": "echo ok"}))),
             (3, 132, 6, _pbytes(2, "user canceled"), b"", self._tool_pl("read_file", json.dumps({"Path": "a.py"}))),
             (4, 132, 2, b"", b"", self._tool_pl("run_command", json.dumps({"CommandLine": "sleep 9"})))])
        con.commit()
        con.close()
        (trdir / "transcript_full.jsonl").write_text(
            "".join(json.dumps({"type": "GENERIC", "step_index": i, "status": "RUNNING", "content": "working"}) + "\n"
                    for i in (2, 3, 4)),
            encoding="utf-8")
        ctx = A.parse(str(dbp), keep_ctx=True, home=str(home))["ctx"]
        tcs = [b for b in ctx if b["k"] == "tool_call"]
        # step 2: DB DONE 清除 stale running_result，且不伪造空结果块
        self.assertIsNone(tcs[0].get("result_idx"))
        self.assertFalse(tcs[0].get("running_result"))
        # step 3: DB CANCELED 补回带 error_details 文本的 failed/tool_status 结果块
        self.assertFalse(tcs[1].get("running_result"))
        r3 = ctx[tcs[1]["result_idx"]]
        self.assertEqual((r3["tool_status"], r3["link_basis"], r3["t"]), ("canceled", "id", "user canceled"))
        # step 4: DB 仍为 2，保留 running_result
        self.assertTrue(tcs[2].get("running_result"))

        def hit_fn(text, term, cap):
            pos = text.find(term)
            return ([pos] if pos >= 0 else []), 1
        st, rows = A.search_blocks_early(str(dbp), "user canceled", 5, hit_fn)
        self.assertIn(st, ("complete", "done", "full"))
        self.assertEqual(rows[0][0], tcs[1]["result_idx"])

    def test_parallel_tools_list_and_call_brief(self):
        from unittest import mock
        import gen_trace
        import trace_server
        sid = "ffff1111-2222-3333-4444-555566667777"
        home = self._make_home()
        dbp = self._build(
            sid, home,
            [(2, "read_file", json.dumps({"Path": "a.py"})),
             (3, "run_command", json.dumps({"CommandLine": "ls"})),
             (4, "run_command", json.dumps({"CommandLine": "pwd"}))],
            [{"type": "PLANNER_RESPONSE", "step_index": 2,
              "created_at": "2026-12-30T10:00:00+08:00",
              "input_tokens": 20000, "cache_read_tokens": 0, "output_tokens": 50,
              "model": "gemini-helium",
              "tool_calls": [{"name": "read_file"}, {"name": "run_command"}, {"name": "run_command"}]}])
        with mock.patch.object(A, "AG_HOME", str(home)):
            _, calls, _, _ = gen_trace.build("antigravity://" + sid, full=True)
        self.assertEqual(calls[0]["tool"], "read_file×3")
        self.assertEqual(calls[0]["tools"], ["read_file", "run_command", "run_command"])
        brief = trace_server.call_brief(calls[0])
        self.assertEqual(brief["tool"], "read_file×3")
        self.assertEqual(brief["tools"], ["read_file", "run_command", "run_command"])
        self.assertTrue(dbp.exists())

    def test_compaction_inference_manual_auto_and_model_switch_guard(self):
        from unittest import mock
        import gen_trace
        sid = "12121212-3434-5656-7878-909090909090"
        home = self._make_home()
        dbdir = home / "conversations"
        trdir = home / "brain" / sid / ".system_generated" / "logs"
        trdir.mkdir(parents=True, exist_ok=True)
        dbp = dbdir / (sid + ".db")
        con = sqlite3.connect(str(dbp))
        con.execute("create table steps (idx integer primary key, step_type integer, metadata blob, step_payload blob)")
        con.execute("create table gen_metadata (idx integer primary key, data blob)")
        con.execute("create table trajectory_metadata_blob (id text, data blob)")
        con.executemany(
            "insert into steps values (?,?,?,?)",
            [(1, 14, b"", _pbytes(19, _pbytes(2, "开始任务"))),
             (2, 132, b"", self._tool_pl("read_file", json.dumps({"Path": "big.py"}))),
             (3, 14, b"", _pbytes(19, _pbytes(2, "/compact"))),
             (4, 15, b"", _pbytes(20, _pbytes(1, "summary"))),
             (5, 132, b"", self._tool_pl("run_command", json.dumps({"CommandLine": "echo hi"}))),
             (6, 15, b"", _pbytes(20, _pbytes(1, "after"))),
             (7, 15, b"", _pbytes(20, _pbytes(1, "switched")))])
        con.commit()
        con.close()
        tr_rows = [
            {"type": "PLANNER_RESPONSE", "step_index": 2, "created_at": "2026-12-30T10:00:00Z",
             "input_tokens": 300000, "cache_read_tokens": 0, "output_tokens": 100, "model": "gemini-helium"},
            {"type": "PLANNER_RESPONSE", "step_index": 4, "created_at": "2026-12-30T10:01:00Z",
             "input_tokens": 25000, "cache_read_tokens": 0, "output_tokens": 50, "model": "gemini-helium"},
            {"type": "PLANNER_RESPONSE", "step_index": 5, "created_at": "2026-12-30T10:02:00Z",
             "input_tokens": 510000, "cache_read_tokens": 0, "output_tokens": 50, "model": "gemini-4-neon"},
            {"type": "PLANNER_RESPONSE", "step_index": 6, "created_at": "2026-12-30T10:03:00Z",
             "input_tokens": 26000, "cache_read_tokens": 0, "output_tokens": 50, "model": "gemini-4-neon"},
            {"type": "PLANNER_RESPONSE", "step_index": 7, "created_at": "2026-12-30T10:04:00Z",
             "input_tokens": 200000, "cache_read_tokens": 0, "output_tokens": 50, "model": "claude-opus-5-5"},
        ]
        # 追加一条无 /compact 的跨模型下降，验证不会被误判为压缩
        tr_rows.append({"type": "PLANNER_RESPONSE", "step_index": 8, "created_at": "2026-12-30T10:05:00Z",
                        "input_tokens": 90000, "cache_read_tokens": 0, "output_tokens": 50, "model": "gemini-helium"})
        (trdir / "transcript_full.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in tr_rows), encoding="utf-8")
        with mock.patch.object(A, "AG_HOME", str(home)):
            ctx, calls, meta, _ = gen_trace.build("antigravity://" + sid, full=True)
        cps = meta["_compactions"]
        self.assertEqual([cp["kind"] for cp in cps], ["manual_compact", "pin_drop"])
        self.assertTrue(all(cp["inferred"] for cp in cps))
        self.assertEqual(ctx[cps[0]["at"]]["t"], "/compact")
        self.assertEqual(calls[1]["vf"], cps[0]["at"])
        self.assertTrue(calls[1]["reset_before"])
        self.assertEqual(calls[3]["vf"], cps[1]["at"])
        self.assertTrue(calls[3]["reset_before"])
        self.assertFalse(calls[5].get("reset_before"))
        uses = gen_trace._block_uses(calls, len(ctx))
        self.assertEqual(uses[0], 1)
        self.assertEqual(history.coverage({"src": "antigravity"}), "inferred")


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        _TMP.cleanup()
