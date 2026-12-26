"""Codex 多分片等待回归。仅通过隔离服务的公开 HTTP 接口和真实 CLI 读虚构历史。"""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import cli
from scripts import test_wait_e2e
from scripts.test_codex_turns import event, message, record, rollout


def at(second, *rows):
    return [dict(row, timestamp=f"2026-12-26T16:10:{i:02d}.000Z")
            for i, row in enumerate(rows, second)]


def turn(tid, second, *, calls=0, extra=()):
    usage = [record("token_usage_record", turn_id=tid, usage={"input_tokens": 50})
             for _ in range(calls)]
    answer = "answer-" + tid
    return at(second, event("task_started", tid), message("request-" + tid, role="user"),
              *extra, *usage, message(answer, phase="final_answer", turn_id=tid),
              event("task_complete", tid, last_agent_message=answer))


def append(path, rows):
    with path.open("ab") as f:
        for row in rows:
            f.write(json.dumps(row).encode() + b"\n")


class MultipartWait(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 仅复用隔离服务和 CLI 辅助，不继承其他测试用例。文件名均不含 SID。
        cls.proc = test_wait_e2e.WaitProcess()
        cls.addClassCleanup(cls.proc.doClassCleanups)
        cls.proc.setUpClass()
        cls.old = cls.proc.source.with_name("rollout-original.jsonl")
        cls.proc.source.rename(cls.old)
        cls.new = cls.old.with_name("rollout-resumed.jsonl")

    def setUp(self):
        self.addCleanup(self.new.unlink, missing_ok=True)

    def status(self, **params):
        return cli.fetch("/api/s/" + test_wait_e2e.SID + "/turn-status", params,
                         self.proc.port, self.proc.env["TRACE_TOKEN"], start=False, timeout=5)

    def completed(self, doc, tid, idx):
        data = doc["data"]
        self.assertEqual((data["status"], data["turn_id"]), ("completed", tid), doc)
        self.assertEqual(data["final_reply"], "answer-" + tid)
        self.assertEqual(data["reply_idx"], idx)

    def test_replayed_history_append_after_compaction(self):
        a = turn("A", 0, calls=1)
        b = turn("B", 10, calls=1, extra=[message("checking", phase="commentary"),
                                         record("compacted"), message("also check", role="user")])
        self.old.write_bytes(rollout(a))
        self.new.write_bytes(rollout(a + b[:3]))
        initial = self.status()
        self.assertEqual(initial["data"]["status"], "running", initial)
        self.assertEqual(initial["data"]["turn_id"], "B")
        append(self.new, b[3:])
        self.completed(self.status(turn=initial["meta"]["anchor"], reply=1), "B", 5)
        self.assertNotIn("answer-B", str(self.status()))

    def test_alternating_parts_keep_detail_indices(self):
        # 详情始终选调用最多的旧文件。短文件中的 #0、#1 不能指向旧文件的请求和答复。
        self.old.write_bytes(rollout(turn("A", 0, calls=3)))
        self.new.write_bytes(rollout(turn("B", 10)))
        first = self.status(reply=1)
        self.completed(first, "B", None)
        self.assertEqual(first["data"]["refs"], [])
        self.assertNotIn("answer-B", str(self.status()))
        append(self.old, turn("C", 20))
        self.completed(self.status(reply=1), "C", 3)
        append(self.new, turn("D", 30))
        last = self.status(reply=1)
        self.completed(last, "D", None)
        self.assertEqual(last["data"]["refs"], [])
        self.completed(self.status(turn=first["meta"]["anchor"], reply=1), "B", None)

    def test_new_part_finishes_already_pinned_turn(self):
        b = turn("B", 10)
        self.old.write_bytes(rollout(turn("A", 0, calls=3) + b[:2]))
        # 旧文件没有再写入。新文件没有起点，只有同轮正式答复和终态。
        code, doc = self.proc.launch("--reply", "--timeout", "6", on_read=lambda:
                                     self.new.write_bytes(rollout(b[2:])))
        self.assertEqual(code, 0, doc)
        self.completed(doc, "B", None)
        self.assertTrue(set(doc["data"]["refs"]) <= {2})
        self.assertFalse(doc["data"]["already_finished"])

    def test_next_skips_replay_and_stops_at_first_new_turn(self):
        a = turn("A", 0, calls=1)
        self.old.write_bytes(rollout(a))
        self.new.write_bytes(rollout(a))
        third = self.old.with_name("rollout-later.jsonl")
        self.addCleanup(third.unlink, missing_ok=True)
        later = a + turn("B", 10, calls=1) + turn("C", 20, calls=1)
        code, doc = self.proc.launch("--next", "--reply", "--timeout", "6", on_read=lambda:
                                     third.write_bytes(rollout(later)))
        self.assertEqual(code, 0, doc)
        self.completed(doc, "B", 3)
        self.assertFalse(doc["data"]["already_finished"])
        self.assertNotIn("answer-C", str(doc))

    def test_conflicting_terminal_events(self):
        a = turn("A", 0, calls=1)
        self.old.write_bytes(rollout(a))
        self.new.write_bytes(rollout(a[:2] + at(10, event("turn_aborted", "A"))))
        code, doc = self.proc.launch("--reply", "--timeout", "6")
        self.assertEqual((code, doc["data"]["status"]), (6, "unknown"))
        self.assertNotIn("answer-A", str(doc))


if __name__ == "__main__":
    unittest.main()
