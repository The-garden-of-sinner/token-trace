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


def parse_rows(rows, **header):
    raw = "".join(lines(rows, **header)).encode()
    with patch.object(dsh, "_read_raw", return_value=raw):
        return dsh.parse("sample.jsonl")


def bash_call(cid, step=1):
    return event("tool/call", turn=1, step=step, callId=cid, name="bash",
                 arguments='{"command":"x"}')


def bash_result(cid, text, step=1, **extra):
    msg = dict(role="tool", toolCallId=cid, source=dict(kind="tool", callId=cid),
               content=[dict(type="text", text=text)])
    return event("tool/result", turn=1, step=step, message=msg, **extra)


def settled(cid, status="completed", detail="exit code: 0"):
    return event("job/settled", toolCall=dict(callId=cid, rootCallId=cid),
                 status=status, detail=detail)


def deck(r):
    calls = r["calls"]
    for i, c in enumerate(calls):
        c.setdefault("seq", i + 1)
        c.setdefault("out", [])
        c.setdefault("vf", 0)
        c.setdefault("credit", 0)
        c.setdefault("src", "dsh")
    meta = {"aiTitle": r["title"], "_compactions": r["meta"].get("_compactions", []),
            "_skipped_lines": r["bad"]}
    return {"s": {"id": "dsh-" + r["sid"], "src": "dsh", "ws": r["cwd"], "title": r["title"]},
            "ctx": r["ctx"], "calls": calls, "meta": meta, "compacts": meta["_compactions"],
            "turns": sorted({c["turn"] for c in calls if c["turn"]})}


class DshEvidence(unittest.TestCase):
    def test_bash_exit_codes_from_markers_and_settled(self):
        from core import events
        from server import history
        rows = [start(), user(),
                bash_call("c1"), bash_result("c1", "boom\n[exit code: 2]"),
                bash_call("c2"), bash_result("c2", "all good"), settled("c2"),
                bash_call("c3"), bash_result("c3", "working\n[still running after 50ms; moved to background job j1]"),
                settled("c3", detail="exit code: 1"),
                bash_call("c4"),
                settled("c4", detail="exit code: 1"),
                bash_result("c4", "x\n[exit code: 1]\n\n(Omitted 14401 bytes. Full formatted result stored at: /tmp/x.txt. Use read.)"),
                bash_call("c5"), bash_result("c5", "killed\n[killed by signal: SIGKILL]"),
                bash_call("c6"), bash_result("c6", "stopped"),
                settled("c6", status="killed", detail="signal: SIGTERM"),
                bash_call("c7"), bash_result("c7", "waiting\n[still running after 60000ms; moved to background job j2]")]
        r = parse_rows(rows)
        ctx = r["ctx"]
        cid_at = {i: b.get("cid") for i, b in enumerate(ctx) if b["k"] == "tool_call"}
        events.link_tools(ctx)
        res = {cid_at[a["idx"]]: a
               for a in history.actions({"id": "dsh-sample", "src": "dsh"}, ctx)}
        self.assertEqual((res["c1"]["status"], res["c1"]["status_basis"], res["c1"]["exit_code"]),
                         ("failed", "exit_code", 2))
        self.assertEqual((res["c2"]["status"], res["c2"]["status_basis"], res["c2"]["exit_code"]),
                         ("ok", "exit_code", 0))
        self.assertEqual((res["c3"]["status"], res["c3"]["exit_code"]), ("failed", 1))
        self.assertEqual((res["c4"]["status"], res["c4"]["exit_code"]), ("failed", 1))
        self.assertEqual((res["c5"]["status"], res["c5"]["status_basis"], res["c5"].get("tool_status")),
                         ("failed", "tool_status", "canceled"))
        self.assertEqual(res["c5"]["result_idx"] is not None, True)
        self.assertEqual(ctx[res["c5"]["result_idx"]]["exit_signal"], "SIGKILL")
        self.assertEqual((res["c6"]["status"], res["c6"].get("tool_status")), ("failed", "canceled"))
        self.assertEqual(ctx[res["c6"]["result_idx"]]["exit_signal"], "SIGTERM")
        self.assertIsNone(res["c7"]["exit_code"])
        self.assertEqual((res["c7"]["status"], res["c7"]["status_basis"]), ("unknown", "none"))
        self.assertTrue(ctx[res["c7"]["result_idx"]].get("running_result"))
        self.assertNotIn("running_result", ctx[res["c3"]["result_idx"]])

    def test_non_shell_native_is_error_and_coverage(self):
        """run_code 等非 shell 工具的原生 message.isError 结账与可见区间覆盖口径。"""
        from core import events
        from server import history

        def rc_call(cid):
            return event("tool/call", turn=1, step=1, callId=cid, name="run_code",
                         arguments='{"code":"inspect(1)"}')

        def rc_result(cid, is_error, err=None):
            msg = dict(role="tool", toolCallId=cid, source=dict(kind="tool", callId=cid),
                       isError=is_error, content=[dict(type="text", text="ok" if not is_error else "boom")])
            extra = dict(error=err) if err else {}
            return event("tool/result", turn=1, step=1, message=msg, **extra)

        rows = [start(), user(),
                rc_call("c1"), rc_result("c1", False),
                rc_call("c2"), rc_result("c2", True, dict(code="CODE_RUN_FAILED"))]
        r = parse_rows(rows)
        idx_of = {b.get("cid"): i for i, b in enumerate(r["ctx"]) if b["k"] == "tool_call"}
        events.link_tools(r["ctx"])
        res = {a["idx"]: a for a in history.actions({"id": "dsh-sample", "src": "dsh"}, r["ctx"])}
        by_cid = {cid: res[i] for cid, i in idx_of.items()}
        self.assertEqual((by_cid["c1"]["status"], by_cid["c1"]["status_basis"]),
                         ("ok", "tool_ok"))
        self.assertEqual((by_cid["c2"]["status"], by_cid["c2"]["status_basis"],
                          by_cid["c2"].get("tool_status"), by_cid["c2"].get("tool_error_code")),
                         ("failed", "tool_status", "error", "CODE_RUN_FAILED"))
        self.assertEqual(history.coverage({"src": "dsh"}), "visible_range")
        # 缺 src 或 src 为空/None 的旧会话沿用默认 workbuddy，避免 v_compact 误显示「仅展示标记」。
        self.assertEqual(history.coverage({}), "visible_range")
        self.assertEqual(history.coverage({"src": None}), "visible_range")
        self.assertEqual(history.coverage({"src": ""}), "visible_range")

    def test_tool_ok_boundaries(self):
        """isError 缺失/None、isError=false 但 error 共存、shell 退出码优先。"""
        from core import events
        from server import history

        def rc_call(cid, name="run_code"):
            return event("tool/call", turn=1, step=1, callId=cid, name=name,
                         arguments='{"code":"inspect(1)"}')

        def rc_result(cid, is_error="__absent__", err=None, text="ok"):
            msg = dict(role="tool", toolCallId=cid, source=dict(kind="tool", callId=cid),
                       content=[dict(type="text", text=text)])
            if is_error != "__absent__":
                msg["isError"] = is_error
            extra = dict(error=err) if err else {}
            return event("tool/result", turn=1, step=1, message=msg, **extra)

        rows = [start(), user(),
                rc_call("c1"), rc_result("c1"),                                  # isError 缺失
                rc_call("c2"), rc_result("c2", None),                            # isError=None
                rc_call("c3"), rc_result("c3", False, dict(code="E")),           # isError=false 但 error 共存
                bash_call("c4"), bash_result("c4", "done\n[exit code: 3]"),      # shell 非 0
                rc_call("c5", "bash"), rc_result("c5", False, text="clean")]     # shell isError=false 无标记
        r = parse_rows(rows)
        idx_of = {b.get("cid"): i for i, b in enumerate(r["ctx"]) if b["k"] == "tool_call"}
        events.link_tools(r["ctx"])
        res = {a["idx"]: a for a in history.actions({"id": "dsh-sample", "src": "dsh"}, r["ctx"])}
        by_cid = {cid: res[i] for cid, i in idx_of.items()}
        for cid in ("c1", "c2"):
            self.assertEqual((by_cid[cid]["status"], by_cid[cid]["status_basis"]),
                             ("unknown", "none"), cid)
        # isError=false 但 error 共存时错误优先，不能误标成 tool_ok。
        self.assertEqual((by_cid["c3"]["status"], by_cid["c3"]["status_basis"],
                          by_cid["c3"].get("tool_status")), ("failed", "tool_status", "error"))
        self.assertEqual((by_cid["c4"]["status"], by_cid["c4"]["exit_code"]), ("failed", 3))
        self.assertEqual((by_cid["c5"]["status"], by_cid["c5"]["status_basis"]), ("ok", "exit_code"))

    def test_source_kinds_compaction_and_per_turn(self):
        from core import events
        from server import analytics, history
        rem = event("user/message", role="user", source=dict(kind="runtime-context"),
                    content=[dict(type="text", text="<system-reminder>\ncwd: /tmp\n</system-reminder>")])
        model_change = event("user/message", role="user", source=dict(kind="model-selection"),
                             content=[dict(type="text", text="[model changed: A -> B]")])
        checkpoint = dict(event("user/message", role="user",
                                source=dict(kind="compact-checkpoint", compactionId="k1"),
                                content=[dict(type="text", text="前文摘要")]),
                          surfaceOp=dict(op="replace", startSeq=2, endSeq=12))
        rows = [event("system/message", turn=1, step=1,
                      message=dict(role="system", content=[dict(type="text", text="系统提示正文")])),
                start(), rem, model_change, user(),
                event("assistant/message", turn=1, step=1,
                      message=dict(role="assistant", source=dict(kind="model", model="m"),
                                   content=[dict(type="text", text="第一轮答复")]),
                      usage=dict(inputTokens=5, outputTokens=2)),
                checkpoint,
                event("assistant/message", turn=1, step=2,
                      message=dict(role="assistant", source=dict(kind="model", model="m"),
                                   content=[dict(type="text", text="压缩后答复")]),
                      usage=dict(inputTokens=6, outputTokens=3)),
                end(),
                start(2), user(), assistant("第二轮答复", turn=2, step=1), end(2)]
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "session.v4.jsonl")
            Path(path).write_bytes("".join(lines(rows)).encode())
            r = dsh.parse(path)
            ctx, calls, meta, turns = dsh.build("dsh://sample", file_hint=path)
        kinds = [(b["k"], b.get("origin")) for b in r["ctx"]]
        self.assertEqual(kinds[0], ("injected", None))
        self.assertEqual(r["ctx"][0]["t"], "系统提示正文")
        self.assertEqual(kinds[1], ("injected", None))
        self.assertEqual(kinds[2], ("injected", None))
        self.assertEqual(kinds[3], ("user", None))
        self.assertEqual(kinds[5], ("user", "compact"))
        self.assertEqual(r["ctx"][5]["l"], "压缩摘要")
        self.assertEqual(r["title"], "请求")
        self.assertTrue(all(b.get("turn") in (1, 2) for b in r["ctx"]))
        self.assertEqual(len(meta["_compactions"]), 1)
        cp = meta["_compactions"][0]
        self.assertEqual((cp["at"], cp["kind"], cp["is_summary"]), (5, "compaction", True))
        self.assertEqual(cp["chars"], len("前文摘要"))
        self.assertEqual(r["ctx"][cp["at"]]["t"], "前文摘要")
        # 压缩后的调用 vf 指向摘要块，压缩前调用仍从 0 起
        self.assertEqual([c["vf"] for c in calls], [0, 5])
        events.link_tools(ctx)
        d = deck(r)
        doc = history.brief(analytics, d, {"budget_chars": ["4000"], "actions": ["0"],
                                          "background": ["0"], "kind": ["assistant"],
                                          "per_turn": ["1"]})
        turns_picked = [row["idx"] for row in doc["data"]["dialogue"]]
        self.assertEqual([ctx[i]["t"] for i in turns_picked], ["压缩后答复", "第二轮答复"])
        self.assertEqual(doc["meta"]["user_count"], 2)




if __name__ == "__main__":
    unittest.main()
