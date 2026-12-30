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
from server.turn_status import status
from sources import antigravity, zcode


USER = ("user", "<user_query>检查本次改动</user_query>")
ANSWER = ("assistant", "候选正文")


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
