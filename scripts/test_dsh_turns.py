"""DSH v4 轮次证据。仅使用合成的 JSONL 与临时多帧文件。"""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sources import dsh


TIME = 1798301341000


def event(kind, **data):
    row = dict(type=kind, data=data)
    if kind in ("user/message", "assistant/message", "tool/result"):
        row["surfaceOp"] = "append"
    return row


def start(turn=1):
    return event("turn/start", turn=turn)


def end(turn=1, reason="completed"):
    return event("turn/end", turn=turn, reason=dict(kind=reason))


def user(source="user"):
    return event("user/message", role="user", source=dict(kind=source),
                 content=[dict(type="text", text="请求")])


def assistant(text="答复", *extra, turn=1, step=1, **fields):
    content = ([dict(type="text", text=text)] if text else []) + list(extra)
    message = dict(role="assistant", source=dict(kind="model", model="m"), content=content)
    return event("assistant/message", turn=turn, step=step, message=message, **fields)


def lines(rows, **header):
    meta = dict(type="session", version=4, id="sample", **header)
    records = [meta] + [dict(seq=i, time=TIME+i, **r) for i, r in enumerate(rows)]
    return [json.dumps(r, ensure_ascii=False, separators=(",", ":"))+"\n" for r in records]


def events(*rows, **header):
    raw = "".join(lines(rows, **header)).encode()
    with patch.object(dsh, "_read_raw", return_value=raw):
        return dsh.parse("sample.jsonl")["meta"]["_turn_events"]


class DshTurns(unittest.TestCase):
    def test_status_boundary(self):
        from server.turn_status import status

        def query(rows, **header):
            raw = "".join(lines(rows, **header)).encode()
            with patch.object(dsh, "_read_raw", return_value=raw):
                r = dsh.parse("sample.jsonl")
            return status(dict(r, s=dict(id="dsh-sample", src="dsh")), {"reply": ["1"]})

        rows = [start(), user("runtime-context"), user(), assistant()]
        doc = query(rows)
        self.assertTrue(doc["meta"]["idle_eligible"])
        self.assertEqual(doc["data"]["refs"], [1])
        doc = query(rows+[end(), user("runtime-context")])
        self.assertEqual(doc["data"]["status"], "completed")
        self.assertEqual(doc["data"]["final_reply"], "答复")
        self.assertEqual(doc["data"]["refs"], [1, 2])
        self.assertEqual(doc["meta"]["event_seq"], 4)
        self.assertFalse(query(rows, isSeeded=True)["meta"]["idle_eligible"])
        self.assertEqual(query([user(), assistant()])["data"]["reason"], "no_turn")

    def test_last_step_preserves_blocks_and_usage(self):
        rows = [start(), event("step/start", turn=1, step=1), user(), user("runtime-context"),
                assistant("进度", dict(type="tool-call", id="c", name="bash", arguments="参数"),
                          usage=dict(inputTokens=12, outputTokens=2)),
                event("tool/call", turn=1, step=1, name="bash", callId="c", arguments="参数"),
                event("tool/result", turn=1, step=1, message=dict(toolCallId="c", content="回执")),
                event("step/end", turn=1, step=1), event("step/start", turn=1, step=2),
                user(), event("assistant/attempt", turn=1, step=2), event("llm/retry"),
                assistant("答复", dict(type="reasoning", text="思考"), step=2),
                event("step/end", turn=1, step=2), end()]
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp)/"session.v4.jsonl")
            Path(path).write_bytes("".join(lines(rows)).encode())
            ctx, calls, meta, turns = dsh.build("dsh://sample", file_hint=path)
            full = dsh.parse(path)
            for opts in (dict(lean=True), dict(keep_ctx=False)):
                self.assertNotIn("_turn_events", dsh.parse(path, **opts)["meta"])
            self.assertNotIn("_turn_events", dsh.build("dsh://sample", file_hint=path, lean=True)[2])
            Path(path).write_bytes("".join(lines(rows[:-1])).encode())
            unfinished = dsh.parse(path)
        self.assertEqual(full["ctx"], unfinished["ctx"])
        self.assertEqual(full["calls"], unfinished["calls"])
        self.assertEqual((turns, len(calls), calls[0]["pin"]), ([1], 1, 12))
        self.assertFalse(unfinished["meta"]["_turn_events"][0].get("idle_disabled"))
        first, last = meta["_turn_events"]
        self.assertEqual((first["kind"], first["at"], first["ts"]), ("start", 0, TIME))
        self.assertEqual(last, dict(kind="completed", basis="turn/end", turn_id="1", at=7,
                                    ts=TIME+14, seq=14, reply_idx=6))
        self.assertEqual(ctx[last["reply_idx"]]["t"], "答复")
        for secret in ("请求", "思考", "答复", "参数", "回执"):
            self.assertNotIn(secret, str(meta["_turn_events"]))

    def test_end_reasons_and_empty_turn(self):
        for code, state in (("completed", "completed"), ("error", "failed"),
                            ("interrupted", "aborted"), ("aborted", "aborted"),
                            ("blocked", "unknown"), ("forked", "unknown"),
                            ("max-tokens", "unknown"), ("plugin", "unknown"), ([], "unknown")):
            with self.subTest(code=code):
                last = events(start(), end(reason=code))[-1]
                self.assertEqual(last["kind"], state)
                self.assertNotIn("reply_idx", last)
        self.assertEqual(events(start(), event("turn/end", turn=1, reason=None))[-1]["kind"], "unknown")
        for reason in ("error", "interrupted", "aborted"):
            self.assertNotIn("reply_idx", events(start(), user(), assistant(), end(reason=reason))[-1])

    def test_boundaries_and_bad_records(self):
        rows = [start(), user(), assistant(), end(), start(2), user(), end(2)]
        a, b, c, d = events(*rows)
        self.assertEqual([e["turn_id"] for e in (a, b, c, d)], ["1", "1", "2", "2"])
        self.assertEqual(b["reply_idx"], 1)
        self.assertNotIn("reply_idx", d)
        for rows in ([end()], [start(), end(2)], [start(), user(), assistant(turn=2), end()],
                     [start(), event("step/start", turn=1, step=1), user(),
                      event("step/end", turn=1, step=1), assistant(), end()],
                     [start(), start(), end()], [start(True), end(True)], [start(None), end(None)]):
            self.assertEqual(events(*rows)[-1]["kind"], "unknown")
        self.assertEqual(events(start(None))[0]["turn_id"], "")
        data = lines([start(), user(), assistant(), end()])
        for broken in (data[:2] + ["bad json\n"] + data[2:], data[:2] + data[3:]):
            with patch.object(dsh, "_read_raw", return_value="".join(broken).encode()):
                self.assertEqual(dsh.parse("sample.jsonl")["meta"]["_turn_events"][-1]["kind"], "unknown")

    def test_synthetic_user_and_inherited_history(self):
        for row in (user("runtime-context"), user("goal"), dict(user(), surfaceOp=dict(op="replace")),
                    event("user/message", content="来源缺失")):
            self.assertNotIn("reply_idx", events(start(), row, assistant(), end())[-1])
            self.assertTrue(events(start(), row, assistant())[0]["idle_disabled"])
        inherited = [start(), user(), assistant(), end()]
        self.assertNotIn("reply_idx", events(*inherited, delegationDepth=1)[-1])
        self.assertFalse(events(*inherited, isSeeded=True))
        live = events(*inherited, event("session/end-seed", inherited=True),
                      start(2), user(), assistant(turn=2), end(2), isSeeded=True)
        self.assertEqual([r["turn_id"] for r in live], ["2", "2"])
        self.assertEqual(live[-1]["reply_idx"], 3)

    def test_no_fallback_after_progress_tool_or_attempt(self):
        prefix = [start(), user(), assistant("进度")]
        for tail in ([assistant(interrupted=True)], [assistant("", dict(type="thinking", text="思考"))],
                     [event("assistant/attempt", turn=1, step=2)], [event("llm/retry")],
                     [event("step/start", turn=1, step=2)], [user()],
                     [dict(assistant("替换"), surfaceOp=dict(op="replace"))],
                     [assistant("正文", dict(type="private", text="私有块"))],
                     [assistant("准备调用", dict(type="tool-call", id="t"))],
                     [event("approval/asked", id="a"), event("approval/decided", id="b"), assistant()]):
            with self.subTest(tail=tail):
                self.assertTrue(events(*prefix, *tail)[0]["idle_disabled"])
                self.assertNotIn("reply_idx", events(*prefix, *tail, end())[-1])

    def test_only_matching_receipts_release_pending_tools(self):
        rows = [start(), user(), event("tool/call", turn=1, step=1, callId="c", name="bash")]
        receipt = event("tool/result", turn=1, step=1, message=dict(toolCallId="c"))
        for tail in ([], [dict(receipt, surfaceOp=dict(op="replace"))],
                     [event("tool/result", turn=1, step=1,
                            message=dict(toolCallId="c", source=dict(callId="wrong")))],
                     [event("tool/result", turn=1, step=1, message=dict(toolCallId="unrelated"))]):
            self.assertTrue(events(*rows, *tail, assistant(step=2))[0]["idle_disabled"])
            self.assertNotIn("reply_idx", events(*rows, *tail, assistant(step=2), end())[-1])
        self.assertEqual(events(*rows, receipt, assistant(step=2), end())[-1]["reply_idx"], 3)

    def test_approval_and_parallel_tools(self):
        rows = [start(), user(), assistant("进度", dict(type="tool-call", id="c1"),
                                           dict(type="tool-call", id="c2")),
                event("tool/call", turn=1, step=1, callId="c1", name="bash"),
                event("tool/call", turn=1, step=1, callId="c2", name="bash"),
                event("approval/asked", id="a"), event("approval/decided", id="a"),
                event("tool/result", turn=1, step=1, message=dict(toolCallId="c2"))]
        self.assertTrue(events(*rows, assistant(step=2))[0]["idle_disabled"])
        rows.append(event("tool/result", turn=1, step=1, message=dict(toolCallId="c1")))
        self.assertFalse(events(*rows, assistant(step=2))[0].get("idle_disabled"))

    def test_end_in_separate_zstd_frame(self):
        from scripts.make_demo import _zstd_frames
        data = lines([start(), user(), assistant(), end()])
        blob = _zstd_frames(["".join(data[:-1]), data[-1]])
        if not blob:
            self.skipTest("未安装 zstd 压缩器")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/dsh.SESSION_FILE
            path.write_bytes(blob)
            last = dsh.parse(str(path))["meta"]["_turn_events"][-1]
        self.assertEqual((last["kind"], last["reply_idx"]), ("completed", 1))

    def test_tool_result_is_error_and_error_code(self):
        from core import events
        from server import history
        rows = [start(), user(),
                event("tool/call", turn=1, step=1, callId="c1", name="read_file", arguments="{}"),
                event("tool/result", turn=1, step=1,
                      error={"name": "ImageInputError", "code": "MODEL_DOES_NOT_SUPPORT_IMAGES"},
                      message={"role": "tool", "toolCallId": "c1", "isError": True,
                               "content": [{"type": "text", "text": "Error: unsupported image"}]})]
        raw = "".join(lines(rows)).encode()
        with patch.object(dsh, "_read_raw", return_value=raw):
            r = dsh.parse("sample.jsonl")
        ctx = r["ctx"]
        events.link_tools(ctx)
        acts = list(history.actions({"id": "dsh-sample", "src": "dsh"}, ctx))
        self.assertEqual((acts[0]["status"], acts[0]["status_basis"],
                          acts[0].get("tool_status"), acts[0].get("tool_error_code")),
                         ("failed", "tool_status", "error", "MODEL_DOES_NOT_SUPPORT_IMAGES"))
        self.assertIn("unsupported image", ctx[acts[0]["result_idx"]]["t"])

    def test_system_reminder_classified_as_injected(self):
        rem = event("user/message", role="user", source=dict(kind="runtime-context"),
                    content=[dict(type="text", text="<system-reminder>\ncwd: /tmp\n</system-reminder>")])
        rows = [start(), rem, user(), assistant(), end()]
        raw = "".join(lines(rows)).encode()
        with patch.object(dsh, "_read_raw", return_value=raw):
            r = dsh.parse("sample.jsonl")
        self.assertEqual([b["k"] for b in r["ctx"]], ["injected", "user", "assistant"])
        self.assertEqual(r["title"], "请求")
        self.assertEqual(r["meta"]["_turn_events"][-1]["reply_idx"], 2)


if __name__ == "__main__":
    unittest.main()
