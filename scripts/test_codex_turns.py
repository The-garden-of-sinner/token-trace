"""Codex 的轮次旁证与原始块序号互不干扰。只读临时生成的 rollout。"""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sources import codex


def record(kind, **payload):
    return dict(timestamp="2026-12-26T16:09:01.892Z", type=kind, payload=payload)


def event(name, turn="test-1", **extra):
    return record("event_msg", type=name, turn_id=turn, **extra)


def message(text, role="assistant", **extra):
    return record("response_item", type="message", role=role,
                  content=[dict(type="input_text" if role == "user" else "output_text", text=text)], **extra)


def rollout(rows, sid="sample"):
    meta = record("session_meta", id=sid, cwd="/project")
    return "".join(json.dumps(row, ensure_ascii=False)+"\n" for row in [meta, *rows]).encode("utf8")


class CodexTurns(unittest.TestCase):
    def test_partition_index_never_copies_text(self):
        rows = [event("task_started"), message("secret-ask", role="user"),
                message("secret-progress", phase="commentary"),
                record("response_item", type="function_call", name="shell", arguments="secret-cmd"),
                record("response_item", type="function_call_output", output="secret-body"*2000),
                record("token_usage_record", turn_id="test-1", usage=dict(input_tokens=53)),
                record("compacted"), message("secret-answer", phase="final_answer"),
                event("task_complete", last_agent_message="secret-answer")]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"rollout.jsonl"
            path.write_bytes(rollout(rows))
            summary = codex.parse(str(path), turn_index=True)
            full = codex.parse(str(path))
            key = (4, summary["meta"]["_turn_events"][-1]["reply_digest"])
            single = codex.parse(str(path), turn_index=True, reply_key=key)
            self.assertEqual(single.pop("reply"), "secret-answer")
            self.assertEqual(single, summary)
            self.assertIsNone(codex.parse(str(path), turn_index=True, reply_key=(4, "wrong"))["reply"])
        with patch.object(codex, "_raw_lines", return_value=rollout(rows).splitlines(True)):
            streamed = codex.parse("part.jsonl.zst", turn_index=True)
        self.assertEqual(streamed, summary)
        self.assertNotIn("secret-", str(summary))
        self.assertFalse(summary["ctx"] or summary["calls"])
        ledger = summary["meta"]["_turn_events"]
        self.assertEqual([(e["kind"], e["at"]) for e in ledger],
                         [("start", 0), ("user", 0), ("assistant", 4), ("completed", 5)])
        self.assertEqual(full["ctx"][ledger[2]["at"]]["t"], "secret-answer")
        self.assertEqual(ledger[2]["digest"], ledger[-1]["reply_digest"])

    def test_events_preserve_indices_and_usage(self):
        rows = [event("task_started"), message("检查文档", role="user"),
                message("在查", phase="commentary"),
                record("token_usage_record", turn_id="test-1", usage=dict(input_tokens=81, output_tokens=3)),
                record("compacted"), message("已核实", phase="final_answer"),
                event("task_complete", completed_at=1798301341, last_agent_message="已核实")]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"sample.jsonl"
            path.write_bytes(rollout(rows))
            full = codex.parse(str(path))
            built = codex.build("codex://sample", file_hint=str(path))
            for options in (dict(keep_ctx=False), dict(lean=True)):
                light = codex.parse(str(path), **options)
                self.assertNotIn("_turn_events", light["meta"])
                self.assertNotIn("_turn_messages", light["meta"])
            path.write_bytes(rollout(rows[1:-1]))
            old = codex.parse(str(path))
        self.assertEqual(old["ctx"], full["ctx"])
        self.assertEqual(old["calls"], full["calls"])
        self.assertEqual(full["calls"][0]["pin"], 81)
        self.assertEqual(built[2]["_turn_messages"], {1: ("commentary", ""), 2: ("final_answer", "")})
        start, end = built[2]["_turn_events"]
        self.assertEqual((start["at"], start["kind"], start["turn_id"]), (0, "start", "test-1"))
        self.assertEqual((end["at"], end["kind"], end["ts"]), (3, "completed", 1798301341892))
        self.assertEqual(end["completed_at"], 1798301341000)
        self.assertEqual(end["reply_digest"], hashlib.sha256("已核实".encode()).hexdigest())
        self.assertNotIn("已核实", str(end))

    def test_stream_aliases_errors_and_missing_ids(self):
        rows = [event("turn_started"), event("error", message="transient"),
                record("event_msg", padding={"type": "other", "body": "x"*800},
                       type="turn_complete", turn_id="test-1", error=dict(message="private")),
                event("task_started", "second"), event("turn_aborted", "second", reason="interrupted"),
                event("turn_aborted", None)]
        # 测试流式分支，无需 libzstd。
        with patch.object(codex, "_raw_lines", return_value=rollout(rows).splitlines(True)):
            r = codex.parse("fixture.jsonl.zst")
        self.assertFalse(r["ctx"] or r["calls"])
        e = r["meta"]["_turn_events"]
        self.assertEqual([x["kind"] for x in e], ["start", "failed", "start", "aborted", "aborted"])
        self.assertEqual(e[-1]["turn_id"], "")
        self.assertNotIn("private", str(e))


if __name__ == "__main__":
    unittest.main()
