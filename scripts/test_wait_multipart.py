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


def thread(rows, tid="sample", parent=None, cwd="/project"):
    # Codex SessionMeta.session_id 标识根线程，id 标识当前线程。
    meta = dict(session_id="sample", id=tid, cwd=cwd)
    if parent:
        spawn = dict(parent_thread_id=parent)
        meta.update(parent_thread_id=parent, source=dict(subagent=dict(thread_spawn=spawn)))
    return json.dumps(record("session_meta", **meta)).encode()+b"\n"+rollout(rows).split(b"\n", 1)[1]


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

    def replays(self, rows, count):
        self.old.write_bytes(rollout(rows))
        for i in range(count-1):
            p = self.old.with_name("rollout-copy-%d.jsonl" % i)
            self.addCleanup(p.unlink, missing_ok=True)
            p.write_bytes(rollout(rows))

    def test_next_with_tail_before_start_and_fast_followup(self):
        a = turn("A", 0, calls=3, extra=[record("compacted")])
        self.replays(a, 26)
        self.new.write_bytes(rollout(at(9, message("new task", role="user"))))
        code, doc = self.proc.launch("--next", "--reply", "--timeout", "15", on_read=lambda:
                                     append(self.new, turn("B", 10)+turn("C", 20)))
        self.assertEqual(code, 0, doc)
        self.assertEqual(doc["meta"]["parts"], 27)
        self.completed(doc, "B", None)
        self.assertGreaterEqual(doc["meta"]["polls"], 2)
        self.assertNotIn("answer-C", str(doc))

    def test_unsourced_tail_does_not_erase_pinned_turn_or_return_it_as_latest(self):
        a = turn("A", 0, calls=3)
        self.replays(a, 31)
        anchor = self.status()["meta"]["anchor"]
        self.new.write_bytes(rollout(at(9, message("new task", role="user"))))
        current = self.status(reply=1)
        self.assertEqual(current["meta"]["cursor"], anchor)
        self.assertEqual(current["meta"]["parts"], 32)
        self.assertEqual(current["data"]["status"], "unknown")
        self.assertTrue(current["meta"]["retryable"])
        self.assertIsNone(current["meta"]["anchor"])
        self.assertNotIn("answer-A", str(current))
        self.assertEqual(self.status(after=anchor)["data"]["status"], "waiting")
        self.completed(self.status(turn=anchor, reply=1), "A", 1)
        code, doc = self.proc.launch("--next", "--reply", "--timeout", "1")
        self.assertEqual(code, 4, doc)
        self.assertEqual(doc["meta"]["wait_cursor"], "after:" + anchor)
        self.assertNotIn("answer-A", str(doc))
        append(self.new, turn("B", 10))
        code, doc = self.proc.launch("--cursor", doc["meta"]["wait_cursor"], "--reply", "--timeout", "5")
        self.assertEqual(code, 0, doc)
        self.completed(doc, "B", None)

    def test_replayed_user_and_independent_end(self):
        a = turn("A", 0, calls=3)
        self.old.write_bytes(rollout(a))
        self.new.write_bytes(rollout([a[1]]))
        self.completed(self.status(reply=1), "A", 1)
        # 起点、追加要求和终态散落在三片，终态到达后仍应能拿回锁定的答复。
        b = turn("B", 10)
        append(self.old, b[:1])
        append(self.new, b[1:2])
        anchor = self.status()["meta"]["anchor"]
        third = self.old.with_name("rollout-end.jsonl")
        self.addCleanup(third.unlink, missing_ok=True)
        third.write_bytes(rollout(b[2:]))
        self.completed(self.status(turn=anchor, reply=1), "B", None)

    def test_unbound_request_and_end_never_select_later_task_by_default(self):
        self.old.write_bytes(rollout(turn("A", 0, calls=3)))
        b = turn("B", 10)
        self.new.write_bytes(rollout(b[1:]))
        before = self.status(reply=1)
        self.assertEqual(before["meta"]["part_issue"], "unbound_end")
        code, doc = self.proc.launch("--reply", "--timeout", "6", on_read=lambda:
                                     append(self.new, turn("C", 20)))
        self.assertEqual((code, doc["data"]["status"]), (6, "unknown"), doc)
        self.assertNotIn("answer-", str(doc))
        self.new.write_bytes(rollout([dict(b[1], timestamp=None)]))
        self.assertEqual(self.status()["meta"]["part_issue"], "incomplete_event")

    def test_next_excludes_other_threads_under_same_session_id(self):
        self.old.write_bytes(thread(turn("A", 0, calls=3)))
        for i in range(26):
            p = self.old.with_name("rollout-child-%d.jsonl" % i)
            self.addCleanup(p.unlink, missing_ok=True)
            # 既有直接子代理，也有孙线程和没有 spawn 信息的独立线程。
            parent = ("sample", "child-0", None)[i % 3]
            p.write_bytes(thread(turn("private", 30), "child-%d" % i, parent))
        current = self.status(reply=1)
        self.completed(current, "A", 1)
        self.assertEqual((current["meta"]["parts"], current["meta"]["thread_parts"]), (27, 1))
        self.assertNotIn("private", str(current))
        self.assertNotIn("child-", str(current))
        code, doc = self.proc.launch("--next", "--reply", "--timeout", "15", on_read=lambda:
                                     append(self.old, turn("B", 10)+turn("C", 20)))
        self.assertEqual(code, 0, doc)
        self.completed(doc, "B", 3)
        self.assertEqual(doc["meta"]["thread_parts"], 1)
        self.assertNotIn("private", str(doc))

    def test_root_continuation_even_if_child_becomes_longer(self):
        b = turn("B", 10)
        self.old.write_bytes(thread(turn("A", 0, calls=1)+b[:2]))
        anchor = self.status()["meta"]["anchor"]
        self.new.write_bytes(thread(turn("private", 20, calls=4), "child", "sample")+b'{"type":')
        active = self.status(turn=anchor)
        self.assertEqual(active["data"]["status"], "running", active)
        self.assertFalse(active["meta"]["idle_eligible"])
        third = self.old.with_name("rollout-real-end.jsonl")
        self.addCleanup(third.unlink, missing_ok=True)
        third.write_bytes(thread(b[2:]))
        result = self.status(turn=anchor, reply=1)
        self.completed(result, "B", None)
        self.assertEqual(result["meta"]["thread_parts"], 2)
        self.assertEqual(result["data"]["reply_ref"]["turn"], anchor)
        self.assertNotIn("private", str(result))

    def test_missing_target_and_contradictory_parents_remain_unknown(self):
        self.old.write_bytes(thread(turn("private", 0, calls=1), "child", "sample"))
        for payload, issue in ((None, "target_missing"),
                               (thread(turn("private", 10), "grandchild", "child"), "target_missing"),
                               (thread(turn("private", 10), "sample", "wrong"), "parent")):
            if payload:
                self.new.write_bytes(payload)
            doc = self.status(reply=1)
            self.assertEqual(doc["data"]["reason"], "unverified_parts", doc)
            self.assertEqual(doc["meta"]["part_issue"], issue)
            self.assertFalse(doc["meta"]["retryable"])
            self.assertNotIn("private", str(doc))
            code, result = self.proc.launch("--next", "--reply", "--timeout", "2")
            self.assertEqual(code, 6, result)
            self.assertNotIn("private", str(result))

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

    def test_handoff_only_quotes_the_current_turn(self):
        def handoff(chars):
            return cli.fetch("/api/s/" + test_wait_e2e.SID + "/handoff",
                             {"fresh": 1, "context_chars": chars}, self.proc.port,
                             self.proc.env["TRACE_TOKEN"], start=False, timeout=5)
        self.old.write_bytes(rollout(turn("A", 0, calls=3)))
        latest = turn("B", 10)
        self.new.write_bytes(rollout(latest[:2]))
        pending = handoff(1600)["data"]["context"]
        self.assertEqual(pending["status"]["key"], "running")
        self.assertIsNone(pending["last_reply"])
        self.assertEqual(pending["user_requests"][0]["text"], "request-B")
        append(self.new, latest[2:])
        doc = handoff(1600)
        context = doc["data"]["context"]
        self.assertEqual(context["status"]["key"], "completed")
        self.assertTrue(context["status"]["other_part"])
        self.assertNotIn("answer-A", str(doc))
        self.assertNotIn("request-A", str(doc))
        self.assertEqual(context["last_reply"]["text"], "answer-B")
        self.assertEqual(context["last_reply"]["refs"], [])
        self.assertEqual(context["last_reply"]["idx"], 1)
        self.assertIn("part", context["last_reply"])
        self.assertFalse(doc["data"]["next"]["refs"])
        self.assertNotIn("answer-B", str(handoff(0)))
        self.assertNotIn("request-B", str(handoff(0)))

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

    def test_many_replays_and_fragment_only_reply(self):
        # 26 份历史和一个新文件。相同原生起点只能算一轮。
        a = turn("A", 0, calls=3)
        self.replays(a, 26)
        self.new.write_bytes(rollout(turn("B", 10, extra=(record("compacted"),))))
        doc = self.status(reply=1)
        self.completed(doc, "B", None)
        self.assertEqual(doc["meta"]["parts"], 27)
        ref = doc["data"]["reply_ref"]
        self.assertEqual(ref["idx"], 1)
        self.assertEqual(ref["turn"], doc["meta"]["anchor"])
        self.assertNotIn("rollout-", str(doc))
        self.assertNotIn("answer-B", str(self.status(turn=ref["turn"])))
        self.completed(self.status(turn=ref["turn"], reply=1), "B", None)
        code, cli_doc = self.proc.launch("--reply", "--timeout", "6")
        self.assertEqual(code, 0)
        self.assertEqual(cli_doc["data"]["reply_ref"], ref)

    def test_independent_reply_part_and_hidden_information(self):
        a = turn("A", 0, calls=2)
        self.old.write_bytes(rollout(a[:-2]))
        middle = self.old.with_name("rollout-other.jsonl")
        self.addCleanup(middle.unlink, missing_ok=True)
        middle.write_bytes(rollout(at(3, message("answer-A", phase="final_answer"))))
        self.new.write_bytes(rollout(a[-1:]))
        self.completed(self.status(reply=1), "A", None)
        middle.write_bytes(rollout(at(3, message("answer-A", phase="commentary"))))
        self.assertIsNone(self.status(reply=1)["data"]["final_reply"])
        middle.write_bytes(rollout(at(3, message("answer-A", phase="final_answer")))
                           .replace(b'"/project"', b'"/not-the-project"'))
        mixed = self.status(reply=1)
        self.assertEqual(mixed["data"]["status"], "unknown")
        for secret in ("answer-A", "not-the-project", "rollout-other"):
            self.assertNotIn(secret, str(mixed))

    def test_conflicting_request_and_incomparable_order(self):
        a = turn("A", 0)
        self.old.write_bytes(rollout(a))
        for other in (rollout(a).replace(b"request-A", b"request-other"), rollout(turn("B", 0))):
            self.new.write_bytes(other)
            doc = self.status(reply=1)
            self.assertEqual(doc["data"]["status"], "unknown")
            self.assertNotIn("answer-", str(doc))

    def test_partial_line_recovery_preserves_identity(self):
        a, b = turn("A", 0, calls=2), turn("B", 10)
        self.old.write_bytes(rollout(a))
        partial = json.dumps(b[-1]).encode()
        self.new.write_bytes(rollout(b[:-1])+partial[:8])
        first = self.status(reply=1)
        self.assertTrue(first["meta"]["retryable"])
        self.assertEqual(first["data"]["turn_id"], "B")
        self.assertNotIn("answer-", str(first))

        def finish():
            with self.new.open("ab") as f:
                f.write(partial[8:]+b"\n")
            append(self.new, turn("C", 20))
        code, doc = self.proc.launch("--reply", "--timeout", "6", on_read=finish)
        self.assertEqual(code, 0, doc)
        self.assertEqual(doc["data"]["final_reply"], "answer-B")
        self.assertNotIn("answer-C", str(doc))

    def test_visibility_during_multipart_wait(self):
        from core.privacy import PrivacyRules
        b = turn("B", 10)
        self.old.write_bytes(rollout(turn("A", 0, calls=3)))
        self.new.write_bytes(rollout(b[:2]))
        def revoke():
            PrivacyRules(sessions={test_wait_e2e.SID: True}).save(self.proc.privacy)
            append(self.new, b[2:])
        try:
            code, doc = self.proc.launch("--reply", "--timeout", "6", on_read=revoke)
            self.assertEqual(code, 7, doc)
            self.assertFalse(doc["ok"])
            self.assertNotIn("answer-B", str(doc))
        finally:
            PrivacyRules().save(self.proc.privacy)

    def test_resume_between_cli_processes(self):
        a = turn("A", 0, calls=3)
        self.old.write_bytes(rollout(a))
        code, baseline = self.proc.launch("--next", "--timeout", "1")
        self.assertEqual(code, 4, baseline)
        cursor = baseline["meta"]["wait_cursor"]
        self.assertTrue(cursor.startswith("after:"))
        self.new.write_bytes(rollout(turn("B", 10)[:2]))
        code, active = self.proc.launch("--cursor", cursor, "--timeout", "1")
        self.assertEqual(code, 4, active)
        pinned = active["meta"]["wait_cursor"]
        self.assertTrue(pinned.startswith("turn:"))
        append(self.new, turn("B", 10)[2:]+turn("C", 20))
        for token in (cursor, pinned):
            code, result = self.proc.launch("--cursor", token, "--reply", "--timeout", "5")
            self.assertEqual(code, 0, result)
            self.completed(result, "B", None)
            self.assertNotIn("answer-C", str(result))
        code, result = self.proc.launch("--cursor", "turn:"+"0"*32, "--reply", "--timeout", "5")
        self.assertEqual(code, 6)
        self.assertNotIn("answer-", str(result))

    def test_conflicting_terminal_events(self):
        a = turn("A", 0, calls=1)
        self.old.write_bytes(rollout(a))
        self.new.write_bytes(rollout(a[:2] + at(10, event("turn_aborted", "A"))))
        code, doc = self.proc.launch("--reply", "--timeout", "6")
        self.assertEqual((code, doc["data"]["status"]), (6, "unknown"))
        self.assertNotIn("answer-A", str(doc))

    def test_user_and_reply_arrive_in_separate_continuation(self):
        b = turn("B", 10)
        self.old.write_bytes(rollout(turn("A", 0, calls=3)+b[:1]))
        self.new.write_bytes(rollout(b[1:2]))
        active = self.status()
        self.assertEqual(active["data"]["status"], "running")
        self.assertFalse(active["meta"]["idle_eligible"])
        append(self.new, b[2:])
        self.completed(self.status(turn=active["meta"]["anchor"], reply=1), "B", None)
        append(self.new, at(30, message("a new task", role="user")))
        self.assertEqual(self.status()["data"]["status"], "unknown")

    def test_mcp_reconnect_catches_first_turn_without_reply_text(self):
        from scripts.test_mcp import exchange, handshake, message as rpc
        a = turn("A", 0, calls=3)
        self.old.write_bytes(rollout(a))
        self.new.write_bytes(rollout(a))
        def short_wait(args):
            rows = exchange(["--sid", test_wait_e2e.SID, "--with-wait"], self.proc.env, handshake() + [
                rpc("tools/call", 3, name="tt_wait", arguments=dict(timeout_seconds=1, **args))])
            result = rows[-1]["result"]
            self.assertFalse(result["isError"])
            self.assertNotIn("answer-", str(result))
            return json.loads(result["content"][0]["text"])
        before = short_wait({"next": True})
        self.assertEqual(before["data"]["status"], "timeout")
        append(self.new, turn("B", 10)+turn("C", 20))
        after = short_wait({"cursor": before["meta"]["wait_cursor"]})
        self.assertEqual(after["data"]["turn_id"], "B")
        self.assertEqual(after["data"]["status"], "completed")
        self.assertNotIn("final_reply", after["data"])
        later = short_wait({"cursor": after["meta"]["next_cursor"]})
        self.assertEqual(later["data"]["turn_id"], "C")
        self.assertEqual(later["data"]["status"], "completed")
        self.assertNotIn("final_reply", later["data"])

    def test_continue_after_reply_even_if_another_turn_finished(self):
        self.old.write_bytes(rollout(turn("A", 0, calls=3)))
        code, initial = self.proc.launch("--reply", "--timeout", "5")
        self.assertEqual(code, 0)
        cursor = initial["meta"]["next_cursor"]
        self.new.write_bytes(rollout(turn("B", 10)+turn("C", 20)))
        for expected in ("B", "C"):
            code, result = self.proc.launch("--cursor", cursor, "--reply", "--timeout", "5")
            self.assertEqual(code, 0)
            self.completed(result, expected, None)
            self.assertNotEqual(cursor, result["meta"]["next_cursor"])
            cursor = result["meta"]["next_cursor"]
        code, no_more = self.proc.launch("--cursor", cursor, "--timeout", "1")
        self.assertEqual(code, 4)
        self.assertEqual(no_more["meta"]["wait_cursor"], cursor)
        self.assertNotIn("next_cursor", no_more["meta"])

    def test_status_source_part_and_non_main_compaction(self):
        from core import handoff_text

        def fetch_handoff(chars=1600):
            return cli.fetch("/api/s/" + test_wait_e2e.SID + "/handoff",
                             {"fresh": 1, "context_chars": chars}, self.proc.port,
                             self.proc.env["TRACE_TOKEN"], start=False, timeout=5)

        # 1) 最新轮次起始在主分片，终态与答复在分片 2；同时分片 1 有旧压缩，分片 2 有更新压缩(response_item compaction)。
        a = turn("A", 0, calls=3, extra=(record("compacted"),))
        b = turn("B", 10, extra=(record("response_item", type="compaction"),))
        self.old.write_bytes(rollout(a + b[:2]))
        self.new.write_bytes(rollout(b[2:]))
        doc = fetch_handoff()
        data, meta = doc["data"], doc["meta"]
        st = data["context"]["status"]
        self.assertEqual(st["key"], "completed")
        self.assertTrue(st["other_part"])
        self.assertEqual(st["start_part"], 1)
        self.assertEqual(st["source_part"], 2)
        rendered = handoff_text.sheet(data, meta)
        self.assertIn("起始分片 1，状态来自分片 2", rendered)
        # 压缩标记来自分片 2（索引按该分片计），主分片 last_compaction 不混片号。
        comp = meta["compaction_ref"]
        self.assertEqual(comp["part"], 2)
        self.assertEqual(comp["kind"], "compaction")
        self.assertIn("最近压缩 分片 2 #0，只有标记", rendered)
        self.assertIn("主分片最近 #", rendered)
        self.assertIsInstance(meta["last_compaction"], int)
        # 跨分片答复时，audit 不会用主分片旧操作误证新轮次。
        b_push = at(10, event("task_started", "B"),
                    message("push", role="user"),
                    message("已推送，且全部测试通过", phase="final_answer", turn_id="B"),
                    event("task_complete", "B", last_agent_message="已推送，且全部测试通过"))
        self.old.write_bytes(rollout(a))
        self.new.write_bytes(rollout(b_push))
        audit_doc = cli.fetch("/api/s/" + test_wait_e2e.SID + "/audit",
                              {"fresh": 1}, self.proc.port,
                              self.proc.env["TRACE_TOKEN"], start=False, timeout=5)
        self.assertEqual(audit_doc["data"]["evidence_scope"], "main_part_only")
        self.assertTrue(all(c["status"] == "unverified" for c in audit_doc["data"]["claims"]))
        self.assertTrue(all("操作证据仅来自主分片" in c["reason"] for c in audit_doc["data"]["claims"]))

        # 2) 起始、终态、答复分别在 3 个分片：source_part 指向终态分片，refs 不串片。
        third = self.old.with_name("rollout-reply-only.jsonl")
        self.addCleanup(third.unlink, missing_ok=True)
        c = turn("C", 20)
        self.old.write_bytes(rollout(a + c[:2]))
        self.new.write_bytes(rollout(c[-1:]))
        third.write_bytes(rollout(c[2:3]))
        split_doc = fetch_handoff()
        split_st = split_doc["data"]["context"]["status"]
        self.assertEqual(split_st["key"], "completed")
        self.assertTrue(split_st["other_part"])
        self.assertEqual(split_st["start_part"], 1)
        self.assertIn(split_st["source_part"], (2, 3))
        self.assertTrue(all(0 <= i < 10 for i in split_st["refs"]))
        # 3) 跨分片缺失压缩时间戳时标明顺序待核实，不伪造完整排序。
        no_ts_old = dict(record("compacted"))
        no_ts_old.pop("timestamp", None)
        self.old.write_bytes(rollout(turn("A", 0, calls=3) + [no_ts_old]))
        self.new.write_bytes(rollout(turn("B", 10, extra=(record("compacted"),))))
        amb_doc = fetch_handoff()
        self.assertTrue(amb_doc["meta"]["compaction_ref"]["ambiguous"])
        self.assertIn("顺序待核实", handoff_text.sheet(amb_doc["data"], amb_doc["meta"]))
        third.unlink(missing_ok=True)

        # 4) 主分片操作证据时间范围出现在 meta 与范围说明中；同轮重放时主分片优先不误报 other_part。
        replay_turn = turn("A", 0, calls=3, extra=[
            record("response_item", type="function_call", name="exec_command", call_id="c1",
                   arguments=json.dumps({"cmd": "pytest"})),
            record("response_item", type="function_call_output", call_id="c1",
                   output=json.dumps({"chunk_id": "x", "wall_time_seconds": 0.1, "exit_code": 0, "output": "1 passed"})),
        ])
        self.old.write_bytes(rollout(replay_turn))
        self.new.write_bytes(rollout(replay_turn))
        replay_doc = fetch_handoff()
        self.assertIn("main_part_range", replay_doc["meta"])
        expected_stamp = replay_doc["meta"]["main_part_range"]["from"][5:16].replace("T", " ")
        self.assertIn(expected_stamp, handoff_text.scope_notes(replay_doc["meta"]))
        self.assertNotIn("other_part", replay_doc["data"]["context"]["status"])
        self.assertEqual(replay_doc["data"]["context"]["status"]["source_part"], 1)


if __name__ == "__main__":
    unittest.main()
