"""只读状态测试。原生事件、进度、压缩和工具均使用临时虚构记录。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import test_agent as agent
from scripts.test_codex_turns import event, message, record, rollout
from server import codex_parts, turn_status
from sources import codex


def read(rows, **q):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/"sample.jsonl"
        path.write_bytes(rollout(rows))
        ctx, calls, meta, _ = codex.build("codex://sample", file_hint=str(path))
    d = dict(s=dict(id="codex-sample", src="codex"), ctx=ctx, calls=calls, meta=meta)
    return turn_status.status(d, {k: [str(v)] for k, v in q.items()})


def begin(tid):
    return [event("task_started", tid), message("request", role="user")]


def done(tid):
    return [message("answer-"+tid, phase="final_answer"),
            event("task_complete", tid, completed_at=1798301341, last_agent_message="answer-"+tid)]


class Turns(unittest.TestCase):
    def test_multipart_growth_requires_known_boundary_and_intact_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"part.jsonl"
            path.write_bytes(rollout(begin("A")))
            st = path.stat()
            group = [(str(path), (st.st_mtime_ns, st.st_size))]
            snap = dict(group=group, stamps=codex_parts.stamps(group), dirty=False)
            self.assertIsNone(codex_parts.snapshot_change(snap))
            with path.open("ab") as f:
                f.write(json.dumps(message("progress", phase="commentary")).encode()+b"\n")
            self.assertEqual(codex_parts.snapshot_change(snap), "growing")
            self.assertEqual(codex_parts.snapshot_change(dict(snap, dirty=True)), "unstable")
            ledger = codex.parse(str(path), turn_index=True)["meta"]["_turn_events"]
            rows, tail = codex_parts.merge([ledger, ()], 0)
            d = dict(s=dict(id="codex-sample", src="codex", _parts=2), ctx=(), calls=(), meta={},
                     _joined=dict(group=[1, 2], rows=rows, tail=tail, thread_parts=2))
            def check(**kwargs):
                return turn_status.status(d, {k: [v] for k, v in kwargs.items()}, unstable=True, growing=True)
            anchor = check()["meta"]["anchor"]
            for doc in (check(turn=anchor, reply="1"), check(after=anchor)):
                self.assertTrue(doc["meta"]["growing"])
                self.assertEqual(doc["data"]["status"], "unknown")
                self.assertIsNone(doc["data"]["ended_at"])
                self.assertNotIn("final_reply", doc["data"])
            self.assertNotIn("growing", check(turn="0"*32)["meta"])
            other = path.with_name("new.jsonl")
            other.write_bytes(path.read_bytes()+b"\n")
            os.replace(other, path)
            self.assertEqual(codex_parts.snapshot_change(snap), "unstable")
            path.write_bytes(b"")
            self.assertEqual(codex_parts.snapshot_change(snap), "unstable")

    def test_strict_terminal(self):
        rows = begin("A") + [message("not the answer", phase="commentary"), record("compacted"),
                             message("addendum", role="user"), event("error", "A")] + done("A")
        initial = read(rows[:-1])
        self.assertEqual(initial["data"]["status"], "running")
        doc = read(rows)
        self.assertEqual(doc["data"]["status"], "completed")
        self.assertEqual(doc["data"]["refs"], [0, 3])
        self.assertNotIn("answer-A", str(doc))
        self.assertNotEqual(initial["meta"]["activity"], doc["meta"]["activity"])
        self.assertEqual(doc["meta"]["anchor"], initial["meta"]["anchor"])
        self.assertEqual(doc["meta"]["time_basis"], "completed_at")
        self.assertEqual(doc["data"]["ended_at"], turn_status.iso(1798301341000))
        self.assertEqual(read(rows, reply=1)["data"]["final_reply"], "answer-A")

    def test_next_and_fixed_even_after_two_turns(self):
        rows = begin("A") + done("A")
        cursor = read(rows)["meta"]["cursor"]
        self.assertEqual(read(rows, after=cursor)["data"]["status"], "waiting")
        rows += begin("B")
        anchor = read(rows)["meta"]["anchor"]
        rows += done("B") + begin("C") + done("C")
        for target in ({"after": cursor}, {"turn": anchor}):
            result = read(rows, reply=1, **target)
            self.assertEqual(result["data"]["final_reply"], "answer-B")
            self.assertEqual(result["data"]["turn_id"], "B")
        self.assertEqual(read(rows, reply=1)["data"]["final_reply"], "answer-C")
        self.assertEqual(read(begin("B"), turn=anchor)["data"]["reason"], "history_changed")

    def test_abort_failure_late_and_ambiguous(self):
        for kind, end in [("aborted", event("turn_aborted", "A")),
                          ("failed", event("task_complete", "A", error={"message": "secret"})),
                          ("unknown", event("turn_aborted", None)),
                          ("unknown", event("task_complete", "other"))]:
            result = read(begin("A")+[end], reply=1)
            self.assertEqual(result["data"]["status"], kind)
            self.assertNotIn("secret", str(result))
        rows = begin("A")+[event("task_complete", "A", last_agent_message="late")]
        self.assertTrue(read(rows)["meta"]["reply_pending"])
        self.assertEqual(read(rows+[message("late", phase="final_answer")], reply=1)["data"]["final_reply"], "late")
        self.assertIsNone(read(rows+[message("late", phase="commentary")], reply=1)["data"]["final_reply"])
        self.assertEqual(read(rows + begin("A"))["data"]["reason"], "ambiguous_turn")
        anchor = read(begin("A"))["meta"]["anchor"]
        old = read(begin("A")+begin("B")+done("B"), turn=anchor, reply=1)
        self.assertEqual(old["data"]["reason"], "superseded")
        self.assertNotIn("answer-B", str(old))

    def test_weak_signal_not_completion(self):
        rows = [message("request", role="user"), message("candidate")]
        doc = read(rows, reply=1)
        self.assertEqual(doc["data"]["reason"], "no_terminal_signal")
        self.assertTrue(doc["meta"]["idle_eligible"])
        self.assertNotIn("candidate", str(doc))
        self.assertEqual(read(rows, reply=1, candidate=1)["data"]["candidate_reply"], "candidate")
        for extra in ([message("checking", phase="commentary")],
                      [record("response_item", type="function_call", name="shell", call_id="pending"),
                       message("waiting")]):
            self.assertFalse(read(rows+extra)["meta"]["idle_eligible"])

    def test_empty_and_reply_boundary(self):
        self.assertEqual(read([])["data"]["reason"], "no_turn")
        rows = begin("A")+[message("z"*4100, phase="final_answer"), event("task_complete", "A")]
        text = read(rows, reply=1)["data"]
        self.assertEqual(len(text["final_reply"]), 4000)
        self.assertTrue(text["truncated"])
        self.assertEqual(read(rows+[message("new", "user")])["data"]["status"], "unknown")
        rows = begin("A")+[message("secret", phase="final_answer", turn_id="B"), event("task_complete", "A")]
        self.assertIsNone(read(rows, reply=1)["data"]["final_reply"])


class Route(unittest.TestCase):
    def test_fresh_and_hidden(self):
        from core.privacy import PrivacyRules
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}):
            agent.setup(Path(tmp))
            home = patch.object(codex, "CODEX_HOME", os.environ["CODEX_HOME"])
            home.start()
            self.addCleanup(home.stop)
            folder = Path(os.environ["CODEX_HOME"])/"sessions"/"2026"/"12"/"27"
            folder.mkdir(parents=True, exist_ok=True)
            source = folder/"rollout-2026-12-27T12-00-00-sample.jsonl"
            rows = begin("A") + done("A")
            source.write_bytes(rollout(rows[:-1]))
            sid = "codex-sample"
            path = "/api/s/"+sid+"/turn-status"
            with patch.object(turn_status, "_turns", wraps=turn_status._turns) as build:
                first = agent.query(path)
                with patch.object(agent.T.STORE, "fresh", side_effect=AssertionError("global rescan")):
                    for _ in range(3):
                        again = agent.query(path, turn=first["meta"]["anchor"])
                        self.assertEqual(again["meta"]["activity"], first["meta"]["activity"])
                self.assertEqual(build.call_count, 1)
            self.assertEqual(first["data"]["status"], "running")
            with source.open("ab") as f:
                f.write(json.dumps(rows[-1]).encode()+b"\n")
            doc = agent.query(path, reply=1, turn=first["meta"]["anchor"])
            self.assertEqual(doc["data"]["final_reply"], "answer-A")
            self.assertNotIn("answer-A", str(agent.query(path)))
            for params in (dict(turn="bad"), dict(turn="0"*32, after="1"*32),
                           dict(candidate="yes"), dict(candidate=1), dict(sid="different"), dict(reply=2)):
                agent.query(path, expected=400, **params)
            token = agent.T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={sid: True}), "display": {}})
            try:
                agent.query(path, expected=404, reply=1)
            finally:
                agent.T.PUBLIC_VIEW.reset(token)
            agent.query("/api/s/absent/turn-status", expected=404)
            with source.open("ab") as f:
                f.write(b'{"unfinished"')
            self.assertTrue(agent.query(path)["meta"]["retryable"])


if __name__ == "__main__":
    unittest.main()
