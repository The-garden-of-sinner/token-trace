"""静默候选不能等同于工作完成。使用内存记录和临时演示数据库。"""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.events import link_tools
from scripts import make_demo
from scripts.handoff_cases import sample
from scripts.test_workbuddy_runs import start, poll
from server.turn_status import iso, status
from sources import antigravity, zcode


USER = ("user", "<user_query>检查本次改动</user_query>")
ANSWER = ("assistant", "候选正文")
# 真实日志时间戳是毫秒级 epoch；过小的纯数字会被 _ms 当作秒归一，导致断言失真。
BASE = 1_700_000_000_000


def query(d, **params):
    return status(d, {k: [str(v)] for k, v in params.items()})


def db_query(src, built):
    ctx, calls, meta, _ = built
    link_tools(ctx)
    return query(dict(s=dict(id="sample", src=src), ctx=ctx, calls=calls, meta=meta),
                 reply=1, candidate=1)


class WeakSources(unittest.TestCase):
    def test_never_claim_success(self):
        for src in ("workbuddy", "antigravity", "zcode"):
            d = sample(USER, ANSWER, src=src)
            r = query(d, reply=1)
            self.assertEqual(r["data"]["status"], "unknown")
            self.assertIsNone(r["data"]["ended_at"])
            self.assertNotIn("候选正文", str(r))
            r = query(d, candidate=1, reply=1)
            self.assertTrue(r["meta"]["idle_eligible"])
            self.assertEqual(r["data"]["candidate_reply"], ANSWER[1])
            self.assertNotIn("final_reply", r["data"])
            d["s"]["is_sub"] = True
            self.assertFalse(query(d)["meta"]["idle_eligible"])

    def test_workbuddy_acp_terminal_events(self):
        import gen_trace

        def build(rows):
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp)/"wb.jsonl"
                p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                             encoding="utf-8")
                ctx, calls, meta, _ = gen_trace.build(str(p), full=True, keep_outputs=True)
            return dict(s=dict(id="wb-native", src="workbuddy", path="x", is_sub=0),
                        ctx=ctx, calls=calls, meta=meta)

        def turn(req, stop=None, answer="完成"):
            rows = [
                {"type": "message", "role": "user", "timestamp": BASE + 1100,
                 "content": [{"type": "text", "text": "<user_query>检查</user_query>"}],
                 "providerData": {"agent": "cli", "conversationRequestId": req,
                                  "startsNewUserRequest": True}},
                {"type": "message", "role": "assistant", "timestamp": BASE + 1200,
                 "content": [{"type": "text", "text": answer}],
                 "providerData": {"agent": "cli", "conversationRequestId": req, "status": "completed"}},
            ]
            if stop is not None:
                rows.append({"type": "acp-terminal-state", "timestamp": BASE + 1300,
                             "requestId": req, "rootRequestId": req, "stopReason": stop,
                             "providerData": {"acpTerminalState": True}})
            return rows

        meta = [{"type": "session-meta", "sessionId": "wb-native", "timestamp": BASE + 1000,
                 "cwd": "/work/demo", "aiTitle": "t"}]
        for stop, want in (("end_turn", "completed"), ("cancelled", "aborted"),
                           ("error", "failed"), ("refusal", "completed")):
            doc = query(build(meta + turn("req-" + stop, stop)), reply=1)
            self.assertEqual((doc["data"]["status"], doc["data"]["basis"]), (want, "acp_" + stop))
            self.assertEqual(doc["data"]["ended_at"], iso(BASE + 1300))
            self.assertEqual(doc["data"]["final_reply"], "完成")
            self.assertEqual(doc["data"]["refs"], [0, 1])
        # 有终态记录的新格式会话里，最后一个尚未写终态的轮次是 running。
        d = build(meta + turn("req-a", "end_turn") + turn("req-b"))
        self.assertEqual(query(d)["data"]["status"], "running")
        # 完全没有 acp-terminal-state 的旧格式仍按未知处理，不能把旧会话误判为运行中。
        old = build(meta + turn("req-old"))
        self.assertEqual(query(old)["data"]["status"], "unknown")
        self.assertEqual(query(old)["data"]["reason"], "no_terminal_signal")

    def test_workbuddy_legacy_inferred_end(self):
        import gen_trace

        def build(rows):
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp)/"wb.jsonl"
                p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                             encoding="utf-8")
                ctx, calls, meta, _ = gen_trace.build(str(p), full=True, keep_outputs=True)
            return dict(s=dict(id="wb-legacy", src="workbuddy", path="x", is_sub=0),
                        ctx=ctx, calls=calls, meta=meta)

        def turn(req, status="completed", usage=True, answer="旧版完成", ts=BASE + 1200, extra=()):
            rows = [
                {"type": "message", "role": "user", "timestamp": ts - 100,
                 "content": [{"type": "text", "text": "<user_query>检查</user_query>"}],
                 "providerData": {"agent": "cli", "conversationRequestId": req,
                                  "startsNewUserRequest": True}},
                {"type": "message", "role": "assistant", "timestamp": ts, "status": status,
                 "content": [{"type": "text", "text": answer}],
                 "providerData": {"agent": "cli", "conversationRequestId": req}},
            ]
            if usage:
                rows[-1]["message"] = {"usage": {"input_tokens": 10, "output_tokens": 2}}
            return rows + list(extra)

        meta = [{"type": "session-meta", "sessionId": "wb-legacy", "timestamp": BASE + 1000,
                 "cwd": "/work/demo", "aiTitle": "t"}]
        doc = query(build(meta + turn("req-old")), reply=1)
        self.assertEqual((doc["data"]["status"], doc["data"]["basis"]), ("completed", "inferred_final_reply"))
        self.assertEqual(doc["data"]["ended_at"], iso(BASE + 1200))
        self.assertEqual(doc["data"]["final_reply"], "旧版完成")
        self.assertEqual(doc["data"]["refs"], [0, 1])
        # 缺少 message.usage、非 completed 状态或其后仍有工具调用时都不能推断。
        for kwargs in ({"usage": False}, {"status": "incomplete"},
                       {"extra": [{"type": "function_call", "timestamp": BASE + 1300, "name": "bash",
                                   "callId": "c1", "arguments": "{}"}]}):
            bad = query(build(meta + turn("req-bad", **kwargs)))
            self.assertEqual(bad["data"]["status"], "unknown")
            self.assertEqual(bad["data"]["reason"], "no_terminal_signal")
        # 前面能推断、最新一轮不能推断时，最新轮仍是未知，不能继承旧轮完成或变成 running。
        mixed = query(build(meta + turn("req-1", ts=BASE + 1200) + turn("req-2", usage=False, ts=BASE + 2200)))
        self.assertEqual(mixed["data"]["status"], "unknown")
        self.assertEqual(mixed["data"]["reason"], "no_terminal_signal")
        # 无原生终态时不能用旧轮推断终态覆盖后续新请求之外的状态。
        self.assertNotIn("final_reply", mixed["data"])

    def test_workbuddy_background_and_approval(self):
        work = start()
        for item in ([work], [work, poll(work, "running", state="running")],
                     [("AskUserQuestion", {}, None)]):
            d = sample(USER, *item, ANSWER, src="workbuddy")
            r = query(d, reply=1, candidate=1)
            self.assertFalse(r["meta"]["idle_eligible"])
            self.assertNotIn("候选正文", str(r))
        d = sample(USER, work, poll(work, "done"), ANSWER, src="workbuddy")
        self.assertTrue(query(d)["meta"]["idle_eligible"])

    def test_workbuddy_boundary(self):
        d = sample(USER, ("user", "<cb_summary>old</cb_summary>"),
                   ("user", "<send_user_message_question_reply>yes</send_user_message_question_reply>"),
                   ("user", "system"), ANSWER, src="workbuddy")
        d["ctx"][3]["origin"] = "task"
        r = query(d)
        self.assertEqual(r["data"]["refs"], [0])
        anchor = r["meta"]["anchor"]
        newer = sample(USER, ANSWER, ("user", "新请求"), ANSWER, src="workbuddy")
        old = query(newer, turn=anchor, reply=1, candidate=1)
        self.assertEqual(old["data"]["reason"], "superseded")
        self.assertNotIn("候选正文", str(old))

    def test_zcode_incomplete_tool_and_model_status(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(make_demo, "OUT", Path(tmp)):
            db = sqlite3.connect(str(make_demo.write_zcode()))
            try:
                db.row_factory = sqlite3.Row
                sid = db.execute("select id from session").fetchone()[0]
                def eligible():
                    return db_query("zcode", zcode.build(db, sid))["meta"]["idle_eligible"]
                self.assertTrue(eligible())
                db.execute("update part set data=? where id=(select id from part where data like '%output%' "
                           "order by time_created desc limit 1)",
                           (json.dumps(dict(type="tool", state=dict(status="running", output="partial"))),))
                self.assertFalse(eligible())
                db.rollback()
                db.execute("update model_usage set assistant_message_id='m-f2', status='cancelled'")
                self.assertFalse(eligible())
                db.rollback()
                db.execute("update message set data=? where id='m-f2'", ('{"role":"system"}',))
                self.assertFalse(eligible())
            finally:
                db.close()

    def test_zcode_error_tool_result_preserved(self):
        from core import events
        from server import history
        with tempfile.TemporaryDirectory() as tmp, patch.object(make_demo, "OUT", Path(tmp)):
            db = sqlite3.connect(str(make_demo.write_zcode()))
            try:
                db.row_factory = sqlite3.Row
                sid = db.execute("select id from session").fetchone()[0]
                mid = db.execute("select id from message limit 1").fetchone()[0]
                db.execute(
                    "insert into part (id, message_id, session_id, time_created, sequence, data) "
                    "values (?,?,?,?,?,?)",
                    ("p-err", mid, sid, 9999999999999, 99,
                     json.dumps({"type": "tool", "tool": "Skill",
                                 "state": {"status": "error", "input": {"skill": "missing"},
                                           "error": "Skill not found: missing"}})))
                ctx, _, _, _ = zcode.build(db, sid)
                events.link_tools(ctx)
                acts = [a for a in history.actions({"id": "zcode-" + sid, "src": "zcode"}, ctx)
                        if a["tool"] == "Skill"]
                self.assertEqual(len(acts), 1)
                self.assertEqual((acts[0]["status"], acts[0]["status_basis"], acts[0].get("tool_status")),
                                 ("failed", "tool_status", "error"))
                self.assertEqual(ctx[acts[0]["result_idx"]]["t"], "Skill not found: missing")
            finally:
                db.close()

    def test_zcode_keeps_full_shell_command(self):
        from core import events
        from server import history
        long_cmd = "echo " + "a" * 140 + " && pytest -q"
        with tempfile.TemporaryDirectory() as tmp, patch.object(make_demo, "OUT", Path(tmp)):
            db = sqlite3.connect(str(make_demo.write_zcode()))
            try:
                db.row_factory = sqlite3.Row
                sid = db.execute("select id from session").fetchone()[0]
                mid = db.execute("select id from message limit 1").fetchone()[0]
                db.execute(
                    "insert into part (id, message_id, session_id, time_created, sequence, data) "
                    "values (?,?,?,?,?,?)",
                    ("p-long-cmd", mid, sid, 9999999999998, 98,
                     json.dumps({"type": "tool", "tool": "Bash",
                                 "state": {"status": "completed", "input": {"command": long_cmd},
                                           "output": "1 passed"}})))
                ctx, _, _, _ = zcode.build(db, sid)
                events.link_tools(ctx)
                act = next(a for a in history.actions({"id": "zcode-" + sid, "src": "zcode"}, ctx)
                           if a["command"].startswith("echo aaa"))
                self.assertEqual(act["command"], long_cmd)
                self.assertEqual(act["status"], "ok")
            finally:
                db.close()

    def test_zcode_tool_usage_bare_exit_sequence_and_labels(self):
        from core import events
        from server import history
        self.assertEqual(history._shell_exit("Exit code 2\nboom", False), 2)
        with tempfile.TemporaryDirectory() as tmp, patch.object(make_demo, "OUT", Path(tmp)):
            db = sqlite3.connect(str(make_demo.write_zcode()))
            try:
                db.row_factory = sqlite3.Row
                sid = db.execute("select id from session").fetchone()[0]
                mid = db.execute("select id from message limit 1").fetchone()[0]
                db.execute("drop table if exists tool_usage")
                db.execute(
                    "create table tool_usage ("
                    "session_id text, tool_call_id text, status text, exit_code integer, "
                    "error_code text, error_message text, cancelled_by_user integer)")
                db.executemany(
                    "insert into message (id, session_id, time_created, sequence, data) values (?,?,?,?,?)",
                    [("m-seq", sid, 9999999999000, 90, json.dumps({"role": "assistant"})),
                     ("m-inj", sid, 9999999999500, 95, json.dumps({"role": "user"}))])
                db.executemany(
                    "insert into part (id, message_id, session_id, time_created, sequence, data) "
                    "values (?,?,?,?,?,?)",
                    # sequence=1 (ts 较晚) 应排在 sequence=2 (ts 较早) 之前
                    [("p-bare", "m-seq", sid, 9999999999020, 1,
                      json.dumps({"type": "tool", "tool": "Bash", "callID": "c-bare",
                                  "state": {"status": "completed", "input": {"command": "false"},
                                            "output": "Exit code 2\nboom"}})),
                     ("p-text", "m-seq", sid, 9999999999010, 2,
                      json.dumps({"type": "text", "text": "after-tool"})),
                     ("p-silent", "m-seq", sid, 9999999999030, 3,
                      json.dumps({"type": "tool", "tool": "Bash", "callID": "c-silent",
                                  "state": {"status": "completed", "input": {"command": "exit 7"},
                                            "output": ""}})),
                     ("p-err", "m-seq", sid, 9999999999040, 4,
                      json.dumps({"type": "tool", "tool": "WebSearch", "callID": "c-err",
                                  "state": {"status": "error", "input": {"q": "x"}}})),
                     ("p-inj", "m-inj", sid, 9999999999500, 0,
                      json.dumps({"type": "text", "text": "<task-notification>\n<task-id>1</task-id>"})),
                     ("p-file", "m-inj", sid, 9999999999501, 1,
                      json.dumps({"type": "file", "mime": "image/png", "url": "zcode-artifact://x"}))])
                db.executemany(
                    "insert into tool_usage values (?,?,?,?,?,?,?)",
                    [(sid, "c-bare", "completed", 2, None, None, 0),
                     (sid, "c-silent", "completed", 7, None, None, 0),
                     (sid, "c-err", "error", None, "3009", "rate limit", 0)])
                ctx, _, _, _ = zcode.build(db, sid)
                i_bare = next(i for i, b in enumerate(ctx) if b.get("cid") == "p-bare")
                i_text = next(i for i, b in enumerate(ctx) if b.get("t") == "after-tool")
                self.assertLess(i_bare, i_text)
                events.link_tools(ctx)
                acts = {a["command"] or a["tool"]: a
                        for a in history.actions({"id": "zcode-" + sid, "src": "zcode"}, ctx)}
                self.assertEqual((acts["false"]["status"], acts["false"]["exit_code"]), ("failed", 2))
                self.assertEqual((acts["exit 7"]["status"], acts["exit 7"]["exit_code"]), ("failed", 7))
                self.assertEqual((acts["WebSearch"]["status"], acts["WebSearch"].get("tool_error_code")),
                                 ("failed", "3009"))
                self.assertEqual(ctx[acts["WebSearch"]["result_idx"]]["t"], "rate limit")
                inj = next(b for b in ctx if "<task-notification>" in b["t"])
                self.assertEqual(inj["k"], "injected")
                img = next(b for b in ctx if b["t"] == "image/png")
                self.assertEqual(img["l"], "附件 · image/png")
            finally:
                db.close()

    def test_ag_tool_steps_and_transcript(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(make_demo, "OUT", Path(tmp)):
            p = make_demo.write_antigravity()
            with patch.object(antigravity, "AG_HOME", str(p.parent.parent)):
                def eligible():
                    return db_query("antigravity", antigravity.build("antigravity://"+p.stem))["meta"]["idle_eligible"]
                # 步骤 132 没有相应的结果，后面即便有助手文本也不能给出候选。
                self.assertFalse(eligible())
                db = sqlite3.connect(str(p))
                try:
                    db.execute("delete from steps where step_type=132")
                    db.commit()
                finally:
                    db.close()
                self.assertTrue(eligible())
                transcript = Path(antigravity._transcript_path(p.stem))
                rows = [json.loads(x) for x in transcript.read_text().splitlines()]
                rows[-1]["step_index"] = 7
                transcript.write_text("".join(json.dumps(r)+"\n" for r in rows))
                self.assertFalse(eligible())


if __name__ == "__main__":
    unittest.main()
